# -*- coding: utf-8 -*-
"""
config.py —— 路径与外部依赖的集中配置

设计原则
--------
1. **默认跨机器可移植**：所有路径默认相对仓库根目录，clone 下来就能跑。
2. **本机特殊路径不进版本库**：写在根目录的 ``config.local.json``
   （已被 .gitignore 忽略），或用环境变量覆盖。
3. **优先级**：环境变量 > config.local.json > 内置默认值。

可用环境变量
------------
STOCK_MARKET_BARS_GZ   全市场日线缓存（.csv.gz，选股/回测用，体积大）
STOCK_IDX300_JSON      沪深300 指数快照（.json，市场中性检验用）
STOCK_MCODE_TOOLS_CLI  mcode-tools CLI 路径（iFinD 连接器调用入口）
"""
import json
import os
import shutil
from pathlib import Path

# ── 仓库结构 ───────────────────────────────────────────────
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
LOGS_DIR = ROOT / "logs"
WEB_DIR = ROOT / "web"
REPORTS_DIR = ROOT / "reports"

# ── 本机覆盖配置（可选，永不进版本库）──────────────────────
_LOCAL = {}
_local_path = ROOT / "config.local.json"
if _local_path.exists():
    try:
        _LOCAL = json.loads(_local_path.read_text(encoding="utf-8"))
    except Exception:
        _LOCAL = {}


def _resolve(key, default, env_name=None):
    """环境变量 > config.local.json > 默认值"""
    env_name = env_name or ("STOCK_" + key.upper())
    v = os.environ.get(env_name)
    if v:
        return Path(v).expanduser()
    v = _LOCAL.get(key)
    if v:
        return Path(v).expanduser()
    return Path(default)


# ── 全市场日线缓存（可选，体积大，不随仓库提供）─────────────
# 用于：技术面选股 / 回测 / 市场中性检验
# 个股分析不依赖它（K 线实时从东财/腾讯拉取）。
def market_bars_gz():
    """全市场近期日线缓存 .csv.gz"""
    return _resolve("market_bars_gz", DATA_DIR / "market_bars.csv.gz",
                    "STOCK_MARKET_BARS_GZ")


def idx300_json():
    """沪深300 指数快照 .json"""
    return _resolve("idx300_json", DATA_DIR / "idx300.json",
                    "STOCK_IDX300_JSON")


# ── mcode-tools CLI（iFinD 连接器调用入口）─────────────────
def _detect_cli():
    """按优先级探测 mcode-tools CLI 路径"""
    for name in ("mcode-tools.cmd", "mcode-tools.exe", "mcode-tools"):
        p = shutil.which(name)
        if p:
            return p
    # MiniMax Code 默认安装位置
    for cand in (Path.home() / ".minimax" / "bin" / "mcode-tools.cmd",
                 Path.home() / ".minimax" / "bin" / "mcode-tools"):
        if cand.exists():
            return str(cand)
    return "mcode-tools.cmd"      # 兜底：交给系统 PATH 解析


def mcode_tools_cli():
    """mcode-tools CLI 路径（用于调用 iFinD 等连接器）"""
    return str(_resolve("mcode_tools_cli", _detect_cli(), "STOCK_MCODE_TOOLS_CLI"))


def has_market_bars():
    """全市场日线缓存是否就绪（决定选股/回测能否用）"""
    try:
        return market_bars_gz().exists()
    except Exception:
        return False


def describe():
    """当前配置概览（启动时打印，方便确认）"""
    return {
        "root": str(ROOT),
        "market_bars_gz": str(market_bars_gz()),
        "market_bars_ready": has_market_bars(),
        "idx300_json": str(idx300_json()),
        "mcode_tools_cli": mcode_tools_cli(),
        "local_config": str(_local_path) if _local_path.exists() else "",
    }


if __name__ == "__main__":
    print(json.dumps(describe(), ensure_ascii=False, indent=2))
