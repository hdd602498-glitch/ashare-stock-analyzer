# data/ —— 数据目录说明

本目录同时存放**可公开的行情衍生数据**与**私有的交易记录**。
`.gitignore` 已按下面两类做了隔离。

---

## 一、已随仓库提供（公开行情衍生数据，可直接用）

| 文件 | 大小 | 用途 | 能否再生 |
|---|---|---|---|
| `universe.pkl` | ~1.9MB | A股全市场 4200+ 只的特征快照（技术面选股用） | 需全市场日线重建 |
| `hk_universe.pkl` | ~1.5MB | 港股/ETF 常用标的池（78 只） | `python scripts/hk_universe.py --build` |
| `a_industry.json` | ~0.8MB | A股行业成分映射 | `python scripts/build_a_industry.py` |
| `hk_industry.json` | ~0.3MB | 港股行业成分映射 | `python scripts/build_hk_industry.py` |
| `sector_boards.json` | ~0.1MB | 板块基础信息 | `python scripts/sector.py` |
| `sector_members.json` | ~0.01MB | 板块成分股 | 同上 |

> 这些文件全部来自**公开行情接口**（东方财富 / 腾讯），不含任何个人交易信息。

---

## 二、不随仓库提供（体积大或含私有数据）

### 1. 全市场日线缓存（约 260MB，超过 GitHub 单文件 100MB 硬限制）

**仅回测需要。** 技术面选股不需要它 —— 快照可以直接从网络重建。

**技术面选股：直接重建快照即可（推荐，无需任何额外文件）**

```powershell
python scripts\update_universe.py
# 从东财并发抓全市场 4200+ 只的 180 根日线 → 重算指标 → 写出 universe.pkl
# 约 2~4 分钟。注意：东财限流时用默认 12 并发即可，不要调更高。
```

**回测：需要全市场日线缓存**

回测要逐日重放 4200 只 × 120 天，数据量远超 GitHub 单文件上限，
需自行准备并通过配置指定路径：

```json
// config.local.json
{
  "market_bars_gz": "D:\\path\\to\\bt_bars_recent.csv.gz"
}
```

也可以用环境变量 `STOCK_MARKET_BARS_GZ` 直接指定。

没有这个文件时：
- **个股分析 / 预测 / 消息面 / 名称解析 —— 完全不受影响**（K线实时从东财/腾讯拉取）
- **技术面选股** —— 运行上面的 `update_universe.py` 重建快照后即可用
- **回测 / 市场中性检验** —— 不可用，页面会给出提示而不是报错

### 2. 沪深300 指数快照（`idx300.json`）

市场中性检验用（剔除大盘涨跌影响）。没有它，回测仍能跑，只是跳过中性检验。

### 3. 个人交易记录（**已 gitignore，永不入库**）

| 文件 | 内容 |
|---|---|
| `predictions.jsonl` | 每次点击「记入预测日志」的预测记录与次日验证结果 |
| `backtest_trades.jsonl` | 全市场回测的逐笔信号明细（约 116MB） |
| `screen_log.jsonl` | 选股留痕（用于验证次日涨幅） |
| `screen_verify.json` | 选股结果的次日正确率统计 |
| `market_realtime.json` | 全市场实时行情快照（运行时缓存） |
| `klines_cache/` | 逐票 K 线缓存（运行时生成） |
| `fast_backtest.json` / `backtest_result.json` | 回测结果输出 |

这些文件全部**可以由脚本重新生成**，唯一不可再生的是你自己的预测历史。
