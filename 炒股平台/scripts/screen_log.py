# -*- coding: utf-8 -*-
"""
screen_log.py —— 选股结果留痕 + 「次日涨幅」验证

解决的问题：
  选股引擎只能告诉你「哪些票符合条件」，但没法回答
  「昨天筛出来的票，今天到底涨了没有？」
  → 所以每次筛选都留一份快照，次日收盘后回填实际涨幅，
    汇总出每个预设的真实正确率。

数据文件：
  data/screen_log.jsonl    每行一条筛选记录（追加写，同日同预设只记一次）
  data/screen_verify.json  验证结果（verify() 重算后整体覆盖）

记录格式：
  {"ts":"2026-11-19 15:10:00", "market":"港股", "preset":"港股强势",
   "data_date":"2026-11-18", "n":3,
   "rows":[{"code":"09890","name":"贪玩","base_date":"2026-11-19",
            "base_price":8.48,"vol_ratio":2.29,"bias20":8.74,...}]}

验证口径：
  base_price = 筛选时刻的可见价格（盘中实时价；没有则用最近收盘价）
  base_date  = 该价格对应的交易日
  next_close = base_date 之后**第一个有日线的交易日**的收盘价
  ret        = (next_close - base_price) / base_price * 100
  上涨        = ret > 0

⚠️ 诚实说明：这个正确率是**该预设本身的实测胜率**，
   不是模型方向预测的胜率。样本少时噪声大，要多积累几天再看趋势。
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "screen_log.jsonl"
OUT = ROOT / "data" / "screen_verify.json"

# 记录里每只票要存的字段（够复现 + 够分析）
KEEP = ("code", "name", "base_price", "base_date", "market", "close",
        "vol_ratio", "bias5", "bias20", "rsi14", "slope20", "ret5",
        "composite", "macd_state", "ma_align")


# ══════════════════════════════════════════════════════════════
#  写入
# ══════════════════════════════════════════════════════════════
def load_log():
    """读取全部筛选记录"""
    out = []
    if not LOG.exists():
        return out
    try:
        for line in LOG.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        pass
    return out


def _key(rec):
    return (rec.get("market"), rec.get("preset"), rec.get("data_date"))


def record(preset, market, sort, rows, data_date="", limit=10):
    """
    留痕一次筛选。
    同一 (市场, 预设, 数据日期) 只记第一条 —— 同一天反复点不会灌水。
    返回 (是否写入, 说明)
    """
    rows = list(rows or [])[:limit]
    if not rows:
        return False, "无命中，未记录"
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "market": market, "preset": preset, "sort": sort,
        "data_date": data_date or "", "n": len(rows), "rows": [],
    }
    for r in rows:
        item = {}
        for k in KEEP:
            if k in r:
                item[k] = r[k]
        code = str(item.get("code") or "")
        if not code:
            continue
        # 基准价：优先用可见的最新价，没有就用最近收盘价
        px = item.get("base_price")
        if px in (None, "", 0):
            px = item.get("last_price")
        if px in (None, "", 0):
            px = item.get("close")
        item["base_price"] = px
        item["base_date"] = item.get("base_date") or item.get("date") or ""
        item["market"] = item.get("market") or market
        rec["rows"].append(item)
    if not rec["rows"]:
        return False, "无有效标的，未记录"
    recs = load_log()
    for i, old in enumerate(recs):
        if _key(old) == _key(rec):
            # 同一天同一预设 → 用最新一次的价格覆盖旧记录
            #（盘中反复点时，保留最后一次看到的价最贴近收盘）
            new = dict(rec)
            new["first_ts"] = old.get("first_ts") or old.get("ts")
            new["ts"] = rec["ts"]
            recs[i] = new
            try:
                with open(LOG, "w", encoding="utf-8") as fp:
                    for r in recs:
                        fp.write(json.dumps(r, ensure_ascii=False) + "\n")
                return True, f"已更新当日该预设的记录（{rec['n']} 只）"
            except Exception as e:
                return False, f"写入失败：{e}"
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True, f"已记录 {rec['n']} 只 → {LOG.name}"
    except Exception as e:
        return False, f"写入失败：{e}"


# ══════════════════════════════════════════════════════════════
#  验证
# ══════════════════════════════════════════════════════════════
def _bars_for(market, code, name="", refresh=True):
    """取日线：优先本地缓存，必要时抓一次（带缓存写回）"""
    import kline_cache
    bars, meta = kline_cache.load(market, code)
    if bars and not refresh:
        return bars
    try:
        import ifind_client as ic
        import market_ids as mid
        nb, _src = ic.daily_bars(code, name, days=180, market=market,
                                  secid=mid.em_secid(market, code))
        if nb and len(nb) >= 30:
            return nb
    except Exception:
        pass
    return bars or []


def _next_close(bars, base_date):
    """
    base_date 之后第一个「已收盘」交易日的收盘价。
    ⚠️ 盘中时当日K线是未完成的（收盘价其实是当前价），不能拿来算涨幅，
       所以 cutoff = 最近一个已收盘交易日（15:00 前算昨天，15:00 后算今天）。
    """
    if not bars or not base_date:
        return None, None
    try:
        import kline_cache
        cutoff = kline_cache.expected_last_date()
    except Exception:
        cutoff = "9999-12-31"
    for b in bars:
        d = b.get("date") or ""
        if base_date < d <= cutoff:
            return d, b.get("close")
    return None, None


def verify(verbose=True, max_fetch=40, sleep=0.5):
    """
    回填所有筛选记录的次日涨幅，产出验证结果。
    max_fetch: 本次最多联网抓多少只票的日线（防限流）
    """
    recs = load_log()
    if not recs:
        out = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "records": [], "by_preset": {}, "summary": {},
               "note": "还没有筛选记录。先去「股票筛选」页点一次筛选，这里就会开始积累。"}
        _write(out)
        return out

    fetched = 0
    results = []
    for rec in recs:
        r2 = dict(rec)
        r2["rows"] = []
        for item in rec.get("rows") or []:
            it = dict(item)
            code = str(it.get("code") or "")
            mkt = it.get("market") or rec.get("market") or "A股"
            base_date = it.get("base_date") or rec.get("data_date") or ""
            base_price = it.get("base_price")
            bars = _bars_for(mkt, code, it.get("name", ""), refresh=False)
            nd, nc = _next_close(bars, base_date)
            if nc is None and fetched < max_fetch:
                # 缓存里还没有 base_date 之后的日线 → 抓一次新的
                fetched += 1
                time.sleep(sleep)
                bars = _bars_for(mkt, code, it.get("name", ""), refresh=True)
                nd, nc = _next_close(bars, base_date)
            if nc is not None and base_price:
                try:
                    it["next_date"] = nd
                    it["next_close"] = round(float(nc), 4)
                    it["ret"] = round((float(nc) - float(base_price)) / float(base_price) * 100, 3)
                    it["up"] = 1 if it["ret"] > 0 else 0
                except (TypeError, ValueError):
                    pass
            it["status"] = "ok" if "ret" in it else "pending"
            r2["rows"].append(it)
        done = [x for x in r2["rows"] if x.get("status") == "ok"]
        r2["verified_n"] = len(done)
        r2["pending_n"] = len(r2["rows"]) - len(done)
        rets = [x["ret"] for x in done]
        r2["avg_ret"] = round(sum(rets) / len(rets), 3) if rets else None
        r2["win_rate"] = round(sum(x["up"] for x in done) / len(done) * 100, 1) if done else None
        r2["best"] = round(max(rets), 3) if rets else None
        r2["worst"] = round(min(rets), 3) if rets else None
        results.append(r2)

    # ── 汇总 ──
    by_preset = {}
    for r in results:
        k = f"{r.get('market','')}/{r.get('preset','')}"
        b = by_preset.setdefault(k, {"market": r.get("market"), "preset": r.get("preset"),
                                     "records": 0, "samples": 0, "wins": 0,
                                     "rets": [], "records_detail": []})
        b["records"] += 1
        b["samples"] += r.get("verified_n", 0)
        b["wins"] += sum(x.get("up", 0) for x in r.get("rows", [])
                         if x.get("status") == "ok")
        b["rets"].extend(x["ret"] for x in r.get("rows", []) if x.get("status") == "ok")
        b["records_detail"].append({
            "ts": r.get("ts"), "data_date": r.get("data_date"),
            "n": r.get("n"), "verified_n": r.get("verified_n"),
            "avg_ret": r.get("avg_ret"), "win_rate": r.get("win_rate"),
            "best": r.get("best"), "worst": r.get("worst"),
            "rows": r.get("rows"),
        })
    for k, b in by_preset.items():
        rets = b.pop("rets")
        b["avg_ret"] = round(sum(rets) / len(rets), 3) if rets else None
        b["win_rate"] = round(b["wins"] / b["samples"] * 100, 1) if b["samples"] else None
        b["best"] = round(max(rets), 3) if rets else None
        b["worst"] = round(min(rets), 3) if rets else None
        b["records_detail"].sort(key=lambda x: x.get("ts") or "", reverse=True)

    all_rets = [x["ret"] for r in results for x in r.get("rows", [])
                if x.get("status") == "ok"]
    all_wins = sum(x.get("up", 0) for r in results for x in r.get("rows", [])
                   if x.get("status") == "ok")
    summary = {
        "records": len(results),
        "samples": len(all_rets),
        "wins": all_wins,
        "avg_ret": round(sum(all_rets) / len(all_rets), 3) if all_rets else None,
        "win_rate": round(all_wins / len(all_rets) * 100, 1) if all_rets else None,
        "best": round(max(all_rets), 3) if all_rets else None,
        "worst": round(min(all_rets), 3) if all_rets else None,
        "pending": sum(r.get("pending_n", 0) for r in results),
    }
    out = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "records": results, "by_preset": by_preset, "summary": summary,
           "note": ("正确率 = 该预设筛出的票在筛选次日收盘的上涨占比；"
                    "样本少时噪声大，建议积累 5 个交易日以上再看趋势。")}
    _write(out)
    if verbose:
        print(f"✓ 验证完成：{summary['records']} 条记录 / {summary['samples']} 个样本"
              f" / 胜率 {summary['win_rate']}% / 平均 {summary['avg_ret']}%"
              f" / 待验证 {summary['pending']}", flush=True)
    return out


def _write(obj):
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def load_verify():
    """读验证结果；日志比结果文件新时自动重算"""
    try:
        if not OUT.exists():
            return verify(verbose=False)
        if LOG.exists() and LOG.stat().st_mtime > OUT.stat().st_mtime:
            # 有新筛选记录 → 重算（这样新记录立刻能看到）
            return verify(verbose=False)
        return json.loads(OUT.read_text(encoding="utf-8"))
    except Exception:
        try:
            return verify(verbose=False)
        except Exception:
            return {"records": [], "by_preset": {}, "summary": {}}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true", help="回填次日涨幅")
    ap.add_argument("--max-fetch", type=int, default=40)
    args = ap.parse_args()
    if args.verify:
        verify(max_fetch=args.max_fetch)
    else:
        recs = load_log()
        print(f"筛选记录 {len(recs)} 条 → {LOG}")
        for r in recs[-10:]:
            print(f"  {r.get('ts')} {r.get('market'):<4} {r.get('preset'):<8} "
                  f"{r.get('n')} 只  基准日 {r.get('data_date')}")
        v = load_verify()
        print(json.dumps(v.get("summary", {}), ensure_ascii=False))
