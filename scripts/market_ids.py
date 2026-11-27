# -*- coding: utf-8 -*-
"""
market_ids.py —— 多市场识别与代码规范化（A股 / 港股 / ETF）

解决港股接入的核心问题：
  · A股 6 位数字（600977）→ 上交所/深交所，后缀 .SH/.SZ
  · 港股 5 位数字（00700 腾讯、09988 阿里、03690 美团）→ 后缀 .HK
    ⚠️ 港股代码常以 0 开头，zfill(6) 会把它变成 000700，必须按 5 位处理
  · A股场内 ETF（513050 中概互联、513010 恒生科技）→ 属于 A股，走 .SH

⚠️ 不支持美股（用户明确不需要，中概走港股 09988 或场内 ETF 513050 即可）。

市场编号（东财 secid 前缀）：
  1  = 沪市A股        0  = 深市A股        116 = 港股
"""
import re

# ── 市场常量 ───────────────────────────────────────────────
MKT_A = "A股"
MKT_HK = "港股"
MKT_ETF = "ETF"

# 港股常见代码 → 名称（用于离线兜底，联网失败时至少能解析）
HK_COMMON = {
    "00700": "腾讯控股", "09988": "阿里巴巴-W", "03690": "美团-W",
    "09618": "京东集团-SW", "01810": "小米集团-W", "09626": "哔哩哔哩-W",
    "09868": "小鹏汽车-W", "09866": "蔚来-SW", "02015": "理想汽车-W",
    "09961": "携程-S", "01024": "快手-W", "09888": "阿里巴巴-SW",
    "00981": "中芯国际", "01347": "华虹半导体", "00939": "建设银行",
    "01299": "友邦保险", "02318": "中国平安", "00388": "香港交易所",
    "00883": "中国海洋石油", "00857": "中国石油股份", "00386": "中国石油化工",
    "01088": "中国神华", "02628": "中国人寿", "02269": "药明生物",
    "02359": "药明康德", "01801": "信达生物", "01211": "比亚迪股份",
    "02382": "舜宇光学", "06862": "海底捞", "09992": "泡泡玛特",
    "02331": "李宁",
    "00728": "中国电信", "00941": "中国移动", "01088": "中国神华",
    "00267": "中信股份", "00443": "香港中旅", "00005": "汇丰控股",
    "00016": "新鸿基地产", "01109": "华润置地", "01918": "中远海控",
    "02018": "瑞声科技", "06098": "广州港", "06808": "高鑫零售",
    "03908": "中金公司", "01088": "中国神华", "09961": "携程-S",
    "09860": "美企点评", "09880": "优必选", "09890": "再鼎医疗",
    "06618": "京东健康", "02171": "科通控股", "09869": "宝尊电商",
    "09992": "泡泡玛特", "06690": "海尔智家", "02208": "金风科技",
    "01787": "山东黄金", "01818": "招金矿业", "02899": "紫金矿业",
}

# A股场内港股/中概相关 ETF（用户常买的中概标的）
A_HK_ETFS = {
    "513050": "中概互联网ETF",
    "513010": "恒生科技ETF",
    "513130": "恒生科技ETF",
    "159740": "恒生科技ETF",
    "513180": "恒生科技指数ETF",
    "513330": "恒生互联网ETF",
    "513360": "恒生科技ETF",
    "159741": "港股通科技30ETF",
    "513090": "香港证券ETF",
    "159892": "港股通消费ETF",
    "513120": "港股通红利低波ETF",
    "513850": "标普500ETF",
}


def _digits(s):
    return re.sub(r"\D", "", s or "")


def detect_market(raw):
    """
    原始输入 → (market, code)

    market ∈ {A股, 港股, ETF}
    code   = 该市场的规范代码（港股 5 位、A股/ETF 6 位）
    """
    s = (raw or "").strip().upper()
    if not s:
        return None, None

    # 已有市场后缀
    for suf, mkt in ((".HK", MKT_HK), (".SH", MKT_A), (".SZ", MKT_A),
                     (".SS", MKT_A)):
        if s.endswith(suf):
            body = s[:-len(suf)]
            if mkt == MKT_HK:
                return MKT_HK, body.zfill(5)
            return MKT_A, body.zfill(6)

    d = _digits(s)
    if not d:
        return None, None

    # 5 位数字 → 港股（港股代码都是 5 位，A股是 6 位）
    if len(d) == 5:
        return MKT_HK, d
    if len(d) == 6:
        # 6 位：ETF 关键字，或已知港股 ETF
        if s in A_HK_ETFS:
            return MKT_ETF, d
        # 港股也可能是 6 位（09988 去掉前导 0 后是 4 位）—— 这里按 A股处理
        return MKT_A, d
    if len(d) < 5:
        # 不足 5 位：可能是港股（00700 → 700）
        if len(d) == 3 and d[0] != "0":
            return MKT_HK, d.zfill(5)
        if len(d) == 4:
            return MKT_HK, d.zfill(5)
    return None, None


def em_secid(market, code):
    """市场+代码 → 东财 secid"""
    if market == MKT_HK:
        return "116." + code.zfill(5)
    if market in (MKT_A, MKT_ETF):
        if code.startswith(("6", "9", "5", "11", "13", "68")):
            return "1." + code
        return "0." + code
    return None


def ifind_symbol(market, code):
    """市场+代码 → iFinD 代码格式"""
    if market == MKT_HK:
        return code.zfill(5) + ".HK"
    if market in (MKT_A, MKT_ETF):
        return code + (".SH" if code[0] in "6895" else ".SZ")
    return None


def ifind_market(market):
    """市场 → iFinD market 枚举（实时快照仅支持 A股/基金/债券/指数）"""
    return {"A股": "A股", "ETF": "基金", "港股": "港股"}.get(market, "A股")


def ifind_supports_realtime(market):
    """iFinD 实时快照是否支持该市场（实测仅 A股/基金/债券/指数）"""
    return market in (MKT_A, MKT_ETF)


def suffix_label(market):
    return {MKT_A: "A股", MKT_HK: "港股", MKT_ETF: "ETF"}.get(market, market)


if __name__ == "__main__":
    tests = ["600977", "002739", "00700", "700", "09988", "03690",
             "00700.HK", "513050", "159740", "腾讯控股"]
    for t in tests:
        m, c = detect_market(t)
        print(f"  {t:<12} → {m:<6} {c:<8} secid={em_secid(m, c) if m else None} "
              f"ifind={ifind_symbol(m, c) if m else None}")
