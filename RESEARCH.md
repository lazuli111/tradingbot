# AI 科技股和加密货币组合研究

`experiments/ai_usdt.py` 用独立账户回放已收盘行情。`tools/ai_shadow.py` 在本机用公开数据按需更新多组模拟。`growth/` 单独实现 USDT Demo 前向和一组四标的虚拟对照，见 [部署、监控与回滚](GROWTH.md)。各组资金、收益、仓位和熔断相互独立。3 倍只用于研究。

股票池包含 NVDA、SNDK，另有 SOXL、SOXS 等对照。组合是探索了不同规则和股票之后选出的，过往收益可能受单一股票、交易成本和区间选择影响。Demo 留空 SNDK 的份额，所以四标的回放的收益不能直接套用到 Demo。

## 信号与定仓

| 档位 | 账户风险倍率 L | 股票风险系数 M | 单只股票计划损失占权益 | 单一币种计划损失占权益 |
| --- | ---: | ---: | ---: | ---: |
| 2 倍基础 | 2 | 2 | 1.33% | 0.33% |
| 2 倍增强 | 2 | 3 | 2.00% | 0.33% |
| 3 倍压力 | 3 | 3 | 3.00% | 0.50% |

1. NVDA、SNDK 各占预算三分之一，BTC、SOL 各六分之一。每个币种计划损失为 `权益 × 权重 × 1% × L`，股票再乘 M。震荡减半只影响股票新开仓，已有仓位的保护和退出照常。风险倍率仅用于模拟仓位，不能直接填入交易所杠杆。账户总名义持仓除以同期权益才是实际总敞口倍数。
2. 股票前日收盘高于 20 日均线则做多，低于则做空，下一常规开盘后 5 分钟执行。止损比例为前日 2 倍 14 日 ATR 除以前日收盘价。BTC、SOL 维持 4 小时 MA 20/50、ADX 至少 20 的入场过滤和 2 ATR 止损。止损后等方向信号切换。
3. 每只股票入场名义金额上限为该份权益的 95%。在每个有信号的美股交易日，若持仓市值超过上限，按交易单位向下取整超额部分并模拟只减仓。未超过时不补仓。减仓时按比例分配入场手续费和已有资金费，不重置剩余仓位的成本与止损。
4. SOXX 的 20 日对数收益年化波动率不低于此前 252 日的第 75 百分位，且 20 日净对数变动绝对值小于每日绝对对数变动之和的 30%，归类为高波动震荡。减半组下一次交易时只给股票新仓一半计划风险。信号计算使用已结束的交易日。
5. 组合相对权益峰值回撤达到 20% 时模拟清仓并锁定。开仓前若较 UTC 当日起始权益低 3% 或更多则阻止开仓。亏损超过 3% 仍可能发生。5 分钟内穿越、跳空、流动性不足、强平、ADL 和服务中断会让损失越过设定线。
6. 手续费每边 5 bp，币种滑点每边 5 bp，股票每边 10 bp。综合压力用股票单边滑点 50 bp、止损和熔断额外 100 bp、股票额外年化名义持有费用 15%，部分减仓不足 5 USDT 时推迟。实际费率、资金费和撮合条件可能变化。

[币安股票永续](https://www.binance.com/en/academy/articles/how-to-trade-stock-perpetual-contracts-on-binance) 是衍生品，不提供股东权利。SOXL 和 SOXS 的[每日杠杆目标](https://www.direxion.com/product/daily-semiconductor-bull-bear-3x-etfs)约为指数的正负三倍。试验未同时买入两只 ETF。已纳入[股息特殊资金费](https://www.binance.com/en/support/faq/detail/7ced719b5e9a4859a1864c2fe657309f)，按 [SNDK 合约调整](https://www.binance.com/en/support/announcement/detail/45119cc3b6ef4eb8b116057df3895279)归一前后价格与数量，11 月 20 日 00:00 到 16:00 UTC 保持空仓。

## 本机公开行情观察

先安装项目依赖，在仓库根目录用独立目录新建计划。每本账以固定的模拟本金起跑。初始化不会覆盖已有计划，后续更新只处理已收盘的 5 分钟 K 线。

```bash
python tools/ai_shadow.py --init --folder reports/ai-usdt/new-run
python tools/ai_shadow.py --update --folder reports/ai-usdt/new-run
```

`original_control` 为 BTC + SOL 对照。`moderate` 是 2 倍基础，`growth` 和 `growth_half` 是两种 2 倍增强方案。`stress_only` 和 `stress_half_only` 是高风险对照。每次更新会验证代码摘要、数量规则和已有权益记录。旧计划变化时应保留历史并对照数据源，另起新计划，避免改写以前的交易。

## 单独评估 Demo 可交易的三个标的

四标的对照包含 SNDK，公开合约的最小下单量也可能与 Demo 不同。要比较 NVDA 的不同交易规则，可以用同一批公开行情和保存的 Demo 数量规则另做一次离线回放。这项研究不需要密钥，不连接交易所，不修改已有模拟账本。

在仓库根目录运行。示例日期用 UTC，起点包含在内，终点不包含在内。两端都要对齐 5 分钟，且位于行情缓存和美股日历覆盖的范围内。

```bash
python -m experiments.demo_compare --cache reports/ai-usdt/new-run/market --demo-rules reports/ai-usdt/demo_rules.json --start-utc "2026-12-14 00:00" --end-utc "2026-12-19 00:00" --capital 1300 --sensitivity
```

`--demo-rules` 是单独留存的 Demo 合约信息。将其 `symbols` 数组按 `symbol` 转为对象，保留 BTCUSDT、SOLUSDT、NVDAUSDT 的原始合约字段和 `filters`。行情目录需要下节列出的三个合约行情、公开合约表，以及至少 280 个决策日前交易日的 NVDA 和 SOXX 日线。两者交易日必须一致。无需 SNDK 行情。

| 组别 | 用于比较的规则 |
| --- | --- |
| `original` | 原版 BTC、SOL 各半，风险倍率 1 |
| `crypto_same` | 保留各六分之一的 BTC、SOL 预算和 2 倍风险倍率，两份股票预算都留空 |
| `trend` / `half` | BTC、SOL 预算同上。NVDA 用三分之一，按趋势开仓。后者在震荡时对股票新仓减半 |
| `wait` | 震荡时暂停股票新仓，可按规则退出已有仓位。非震荡时恢复趋势信号 |
| `hybrid` | 震荡时用 20 日对数价格偏离均值 1.5 个标准差的反向信号，风险减半。回到均值或持有满 5 个交易日退出，非震荡时恢复趋势信号 |
| `stress_half` | 3 倍风险倍率，股票新仓在震荡时减半。仅做压力测试 |

每组从相同本金和空仓开始，保留 SNDK 空额的组不会把钱分给其他标的。输出含分标的净盈亏、费用、回撤、持仓数量和停机时间，期末按标记价估值。`--sensitivity` 增加交易费用与滑点加倍、延迟一根 5 分钟 K 线及综合压力三个独立情景。`goal_equity` 仅为按一年翻倍的匀速复利进度。

数量取整按给定的规则快照。历史价格、资金费和假定的滑点来自公开行情与研究模型。回放没有模拟行情服务中断、漏单、交易所止损价的最小变动单位、逐笔撮合或既有账户峰值。用三标的回放判断规则差异时，仍需单独核对 Demo 成交和交易所账单。

## 离线研究输入

历史脚本使用本地缓存，不会替用户下载完整的历史行情。仓库不分发账本、私有报告或行情缓存。运行单元测试和上述新观察均不需要历史缓存。

- [币安合约公开行情](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information)的合约表以交易对为键存为 `rules.json`。每个合约还需要 `<交易对>-klines.json` 的 1 小时预热数据，`<交易对>-5m-klines.json`、`<交易对>-5m-markPriceKlines.json` 和 `<交易对>-fundingRate.json`。输入保留币安数组及字段格式。跨拆股历史使用未归一价格。
- 扩展区间用 [币安历史档案](https://data.binance.vision/) 5 分钟记录。见 `annual_windows.py` 和 `semiconductor_study.py` 的文件命名、时间边界与缺口校验。年度混合代理对股票用复权日线 OHLC 和假设的年持有成本，不能视作整年的实际股票永续行情。
- 股票日线来自 [Yahoo Finance](https://finance.yahoo.com/quote/SOXX/history/)，以股票代码命名为 `<股票代码>-daily.json`。每日按复权收盘价与原收盘价之比校正所有价格。股票要求前一完整美股交易日已经结束。震荡事件以同类不重叠的 20 个交易日窗口统计，替代股票共享同一天的行情，按日期合并，不能当成独立样本。

## 验证

```bash
python -m pytest -q
```

测试覆盖信号滞后、数量步长、资金费和拆股、部分减仓、组合停机、同类事件不重叠、Demo 端点限制、交易所保护单、异常恢复和看板展示。模拟成交没有验证真实排队、跳空、强平及自动减仓。不得将研究结果视为年化保证。
