# -*- coding: utf-8 -*-
"""
symbol_search.py —— 名称/代码 → 标的解析（A股 / 港股 / ETF）

用东财搜索接口（searchapi.eastmoney.com/api/suggest/get），
它直接返回 secid 前缀与市场类型，比按代码位数猜测可靠得多：
  腾讯控股 → 00700 (116 港股)
  阿里巴巴 → 09988 (116 港股)
  中概互联 → 513050 (1 基金) / 159605 (0 基金)
"""
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import market_ids as mid

SEARCH_URL = ("https://searchapi.eastmoney.com/api/suggest/get?input={q}"
              "&type=14&token=D43BF722C8E33BDC906FB84D85E326E8&count=12")
H = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

# 东财 MktNum → 我方市场（⚠️ 不支持美股，中概走港股/场内ETF）
MKTNUM_MAP = {
    "0": mid.MKT_A, "1": mid.MKT_A, "2": mid.MKT_A, "3": mid.MKT_A,
    "116": mid.MKT_HK,
}


def _search(q, tries=3):
    import requests
    url = SEARCH_URL.format(q=requests.utils.quote(q))
    last = None
    for i in range(tries):
        try:
            import ifind_client as ic
            ic.em_throttle()
            r = requests.get(url, headers=H, timeout=20)
            d = r.json()
            items = (d.get("QuotationCodeTable") or {}).get("Data") or []
            return items
        except Exception as e:
            last = e
            time.sleep(0.8 * (i + 1))
    return []


def _is_main_board(code):
    """
    港股同一公司常有多只，主牌优先：
      00700 腾讯控股（港元主牌） / 80700 腾讯控股-R（人民币柜台）
      03690 美团-W（港元主牌）   / 83690 美团-WR（人民币柜台）
      09988 阿里巴巴-W           / 89988 阿里巴巴-WR
    港股主牌代码通常 < 10000，8xxxx/9xxxx 是人民币柜台或相关产品。
    """
    if not code.isdigit():
        return True
    return int(code) < 10000


def _classify(item):
    """搜索结果 → (market, code, secid)"""
    code = (item.get("Code") or "").strip()
    mktnum = str(item.get("MktNum") or "")
    stype = item.get("SecurityTypeName") or ""
    if not code:
        return None
    mkt = MKTNUM_MAP.get(mktnum)
    if mkt is None:
        mkt, code = mid.detect_market(code)
        if not mkt:
            return None
    if mkt == mid.MKT_A and ("ETF" in stype or "LOF" in stype or "基金" in stype):
        mkt = mid.MKT_ETF
    if mkt == mid.MKT_HK:
        code = code.zfill(5)
    elif mkt in (mid.MKT_A, mid.MKT_ETF):
        code = code.zfill(6)
    secid = f"{mktnum}.{code}" if mktnum else mid.em_secid(mkt, code)
    return mkt, code, secid


def _rank_key(h, prefer=None):
    """
    排序优先级（越小越靠前）：
      0. 港股港元主牌（00700 腾讯、09988 阿里）—— 用户主力市场
      1. A股/ETF 场内（中概互联 513050 等）
      2. 港股人民币柜台（89988）/ 衍生品 / 指数 —— 最后
    """
    mkt = h.get("market")
    t = h.get("type") or ""
    nm = h.get("name") or ""
    if mkt == mid.MKT_HK and h.get("main"):
        base = 0
    elif mkt in (mid.MKT_A, mid.MKT_ETF):
        base = 1
    else:
        base = 2
    # ADR / OTC / 粉单 / 指数 / 德股 → 往后
    if any(k in t for k in ("ADR", "OTC", "粉单", "指数", "期权", "德股")):
        base += 3
    # 名称里带「-W」「-S」「-R」等后缀的次级标的往后
    if mkt == mid.MKT_HK and not h.get("main"):
        base += 2
    if prefer and h.get("market") == prefer:
        base -= 1.2
    return base


def search(q, limit=8, prefer=None):
    """
    名称搜索。返回 list[{market, code, secid, name, type, main}]
    prefer: 优先市场（A股/港股/ETF），None 表示按相关度
    """
    items = _search(q)
    out = []
    seen = set()
    for it in items:
        c = _classify(it)
        if not c:
            continue
        mkt, code, secid = c
        key = (mkt, code)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "market": mkt, "code": code, "secid": secid,
            "name": it.get("Name") or "", "type": it.get("SecurityTypeName") or "",
            "mktnum": str(it.get("MktNum") or ""),
            "main": _is_main_board(code) if mkt == mid.MKT_HK else True,
        })
        if len(out) >= limit:
            break
    out.sort(key=lambda h: (_name_match_score(h, q), _rank_key(h, prefer)))
    # ⚠️ 代码完全匹配优先（搜 PDD 时不要选到 0A2S 这种同名的其它标的）
    exact = [h for h in out if h["code"] == q.upper()]
    if exact:
        out = exact + [h for h in out if h not in exact]
    return out


def _name_match_score(h, q):
    """
    名称与查询词的贴合度（越小越靠前）：
      完全相等 0 > 前缀匹配 1 > 包含 2 > 不含 3
    例：搜「阿里巴巴」→ 阿里巴巴-W(0) 应排在 阿里健康(2) 前面
    """
    nm = (h.get("name") or "").replace(" ", "")
    q2 = (q or "").replace(" ", "")
    if not nm or not q2:
        return 3
    if nm == q2:
        return 0
    if nm.startswith(q2):
        return 1
    if q2 in nm:
        return 2
    return 3


def em_secid_for(market, code, mktnum=None):
    """生成东财 secid（优先用搜索接口返回的 MktNum）"""
    if mktnum:
        return f"{mktnum}.{code}"
    return mid.em_secid(market, code)


def resolve(q, prefer=None):
    """
    解析单个标的 → dict 或 None
    先按代码直查（快），再走名称搜索。
    """
    q = (q or "").strip()
    if not q:
        return None
    mkt, code = mid.detect_market(q)
    looks_like_code = q.isdigit() or (q.isalpha() and q.isupper())
    if mkt and looks_like_code:
        try:
            hits = search(q, limit=5)
            for h in hits:
                if h["code"] == code and h["market"] == mkt:
                    return h
            # 港股 700 这类简写：搜索接口能给出正确主牌
            if hits and mkt == mid.MKT_HK:
                return hits[0]
        except Exception:
            pass
        secid = mid.em_secid(mkt, code)
        return {"market": mkt, "code": code, "secid": secid,
                "name": mid.HK_COMMON.get(code, ""),
                "type": "", "mktnum": secid.split(".")[0] if secid else "",
                "main": True}
    hits = search(q, limit=8, prefer=prefer)
    return hits[0] if hits else None


if __name__ == "__main__":
    for t in ["腾讯控股", "阿里巴巴", "美团", "小米", "中概互联", "00700", "600977", "恒生科技"]:
        h = resolve(t)
        if h:
            print(f"  {t:<10} → {h['market']:<5} {h['code']:<8} {h['name']:<18} "
                  f"secid={h['secid']:<12} {h.get('type','')}")
        else:
            print(f"  {t:<10} → 未找到")
    print("\n--- 「阿里巴巴」全部结果 ---")
    for h in search("阿里巴巴", limit=6):
        print("  ", h["market"], h["code"], h["name"], h["type"], "主牌" if h["main"] else "柜台")
