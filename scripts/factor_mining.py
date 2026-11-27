# -*- coding: utf-8 -*-
"""
factor_mining.py —— 从回测逐笔明细里挖有效子条件

目的：找出在"看涨"方向上真正有正期望的子集
      （整体看涨超额为 0，说明单靠均线/MACD 预测涨跌无效）

方法：
  1. 按多个维度分桶，看各桶的方向胜率 / 超额 / 期望值
  2. 样本外检验：前半段筛条件 → 后半段验证
  3. 只保留「后半段仍成立」的组合

用法：python scripts/factor_mining.py [逐笔明细.jsonl]
"""
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "data" / "backtest_trades.jsonl"


def load(path):
    recs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return recs


def stats(rs, date_base=None):
    """
    返回 (n, 胜率, 基准, 超额pp, 期望值, 均值)

    ⚠️ 基准必须是「同日全样本的无条件上涨率」，
    不能用「子集内实际上涨占比」——对看涨子集两者按定义相等，超额恒为 0。
    """
    if not rs:
        return None
    n = len(rs)
    w = sum(1 for r in rs if r["correct"]) / n * 100
    if date_base:
        exp = []
        for r in rs:
            ub = date_base.get(r["date"], 0.5)
            exp.append(ub if r["dir"] == "看涨" else 1 - ub)
        b = sum(exp) / n * 100
    else:
        b = sum(1 for r in rs if r["actual_pct"] > 0) / n * 100
    pw = [abs(r["actual_pct"]) for r in rs if r["correct"]]
    pl = [abs(r["actual_pct"]) for r in rs if not r["correct"]]
    aw = sum(pw) / len(pw) if pw else 0
    al = sum(pl) / len(pl) if pl else 0
    expect = w / 100 * aw - (1 - w / 100) * al
    avg = sum(r["actual_pct"] for r in rs) / n
    return n, round(w, 1), round(b, 1), round(w - b, 1), round(expect, 2), round(avg, 2)


def make_date_base(recs):
    """按日期统计全样本无条件上涨率"""
    by_day = defaultdict(list)
    for r in recs:
        by_day[r["date"]].append(r["actual_pct"] > 0)
    return {d: sum(v) / len(v) for d, v in by_day.items()}


def bucket_report(recs, title, keyfn, min_n=200, date_base=None):
    print(f"\n{'─'*70}\n【{title}】\n{'─'*70}")
    b = defaultdict(list)
    for r in recs:
        b[keyfn(r)].append(r)
    rows = []
    for k, rs in b.items():
        s = stats(rs, date_base)
        if s and s[0] >= min_n:
            rows.append((k, s))
    rows.sort(key=lambda x: -x[1][3])   # 按超额降序
    print(f"{'分组':<22}{'笔数':>8}{'胜率':>8}{'基准':>8}{'超额pp':>9}{'期望%':>8}{'均值%':>8}")
    for k, s in rows[:14]:
        print(f"{str(k):<22}{s[0]:>8}{s[1]:>8}{s[2]:>8}{s[3]:>+9}{s[4]:>+8}{s[5]:>+8}")
    return rows


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else SRC
    if not path.exists():
        print(f"找不到 {path}")
        return
    recs = load(path)
    print(f"载入 {len(recs)} 笔信号")

    dates = sorted({r["date"] for r in recs})
    split = dates[len(dates) // 2]
    early = [r for r in recs if r["date"] < split]
    late = [r for r in recs if r["date"] >= split]
    print(f"样本切分：拟合段 ≤{split}（{len(early)}笔） | 验证段 >{split}（{len(late)}笔）")

    bull = [r for r in recs if r["dir"] == "看涨"]
    bear = [r for r in recs if r["dir"] == "看跌"]
    print(f"\n看涨 {len(bull)} 笔 ｜ 看跌 {len(bear)} 笔")
    DB = make_date_base(recs)

    print("\n" + "=" * 70)
    print("看涨方向：找有正期望的子集")
    print("=" * 70)
    s = stats(bull, DB)
    print(f"  整体: 胜率{s[1]}% 基准{s[2]}% 超额{s[3]:+}pp 期望{s[4]:+}% 均值{s[5]:+}%")

    bucket_report(bull, "看涨 · 按看涨分(bull)分桶",
                  lambda r: f"bull={int(r.get('bull',0)//10)*10}", date_base=DB)
    bucket_report(bull, "看涨 · 按看跌分(bear)分桶",
                  lambda r: f"bear={int(r.get('bear',0)//10)*10}", date_base=DB)
    bucket_report(bull, "看涨 · 按多空净分分桶",
                  lambda r: f"score={int(r['score']//15)*15}", date_base=DB)
    bucket_report(bull, "看涨 · 按置信度分桶",
                  lambda r: f"conf={int(r['conf']//10)*10}", date_base=DB)
    bucket_report(bull, "看涨 · 按预测幅度分桶",
                  lambda r: f"amp={round((r['pred_hi']-r['pred_lo']),1)}", date_base=DB)
    bucket_report(bull, "看涨 · 按年月分桶", lambda r: r["date"][:7], date_base=DB)

    print("\n" + "=" * 70)
    print("看跌方向")
    print("=" * 70)
    s = stats(bear, DB)
    print(f"  整体: 胜率{s[1]}% 基准{s[2]}% 超额{s[3]:+}pp 期望{s[4]:+}% 均值{s[5]:+}%")
    bucket_report(bear, "看跌 · 按多空净分分桶",
                  lambda r: f"score={int(r['score']//15)*15}", date_base=DB)
    bucket_report(bear, "看跌 · 按年月分桶", lambda r: r["date"][:7], date_base=DB)

    # ── 样本外检验：对每个分桶，在拟合段找超额>0的，验证段再看 ──
    print("\n" + "=" * 70)
    print("样本外检验：拟合段超额的分组，在验证段是否仍成立")
    print("=" * 70)
    for label, subset in (("看涨", bull), ("看跌", bear)):
        for keyname, keyfn in (
            ("score分桶", lambda r: f"score={int(r['score']//15)*15}"),
            ("conf分桶", lambda r: f"conf={int(r['conf']//10)*10}"),
            ("bull分桶", lambda r: f"bull={int(r.get('bull',0)//10)*10}"),
            ("bear分桶", lambda r: f"bear={int(r.get('bear',0)//10)*10}"),
        ):
            be = defaultdict(list); bl = defaultdict(list)
            for r in early:
                be[keyfn(r)].append(r)
            for r in late:
                bl[keyfn(r)].append(r)
            good = []
            for k, rs in be.items():
                st = stats(rs, DB)
                if st and st[0] >= 300 and st[3] > 3:
                    good.append((k, st))
            if not good:
                continue
            good.sort(key=lambda x: -x[1][3])
            print(f"\n  ▸ {label} · {keyname}（拟合段超额>3pp 且 n≥300）")
            for k, st in good[:6]:
                sl = stats(bl.get(k, []), DB)
                if sl:
                    mark = "✓成立" if sl[3] > 0 else "✗失效"
                    print(f"      {k:<18} 拟合 超额{st[3]:+.1f}pp 期望{st[4]:+.2f}% "
                          f"│ 验证 超额{sl[3]:+.1f}pp 期望{sl[4]:+.2f}%  {mark}")


if __name__ == "__main__":
    main()
