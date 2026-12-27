# USDT Demo 切换与回滚

本模块基于现有的 [Linux 双账户部署](DEPLOY.md)，仅用于币安 USDⓈ-M Demo。签名请求固定发往 [Demo REST 主机](https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info)，只允许三个 USDT 合约的指定操作。原有 USDC 策略、风控定时器及账本独立运行。禁止同时启动旧 USDT 进程和新进程。

| 标的 | 权益分配 | 逐仓杠杆 | 计划止损损失占总权益 | 信号 |
| --- | ---: | ---: | ---: | --- |
| BTCUSDT | 1/6 | 2 | 约 0.33% | 4 小时均线 20/50 与 ADX |
| SOLUSDT | 1/6 | 2 | 约 0.33% | 4 小时均线 20/50 与 ADX |
| NVDAUSDT | 1/3 | 1 | 2%，震荡时 1% | 美股前收盘与 20 日均线 |
| SNDKUSDT | 1/3 | 不在 Demo 下单 | 仅四标的模拟使用 | 同 NVDA |

股票按[美股交易日历](https://www.nyse.com/trade/hours-calendars)纽约时间 09:35 决策，当前日历覆盖 2026 至 2028 年，需在到期前更新。停市或公司行动等异常应单独核对。[股票永续](https://www.binance.com/en/support/faq/detail/1b88e951ee42414396b0c3a86ba4be4f)需要账户具备对应交易权限。程序不会接受交易协议。收盘数据缺失时暂停相应处理。日内价格相对前收盘剧烈偏移时，止损实际盈亏可能高于计划。

纽约时间 09:15 至 09:30，两个进程在各自的行情目录预检上一交易日及更早的数据。查询截止到当日纽约零点。如果供应商仍返回当天未完成的行情，就在校验前排除末尾这些行。对齐失败、历史价格缺失、拆股或日历缺口不能直接跳过。预检不发单，决策时重新验证缓存的交易日、实验起点与历史价格。没有匹配缓存时再请求公开数据。

## 执行边界

- 以 Demo USDT 的 `marginBalance` 计权益。启动后从下一个 5 分钟边界开始，保留旧风控峰值。前向账户和独立对照使用同一起点与本金，虚拟账户单独从本金记录峰值。回测和模拟的费用、滑点及震荡判别见 [研究规则](RESEARCH.md)。
- BTC 与 SOL 的行情来自公开永续 K 线。股票方向和 SOXX 震荡状态只使用上一完整交易日及更早的复权日线。每次决策按数量步长向下取整。订单太小就跳过。新仓留足 SNDK 的现金份额，持仓后的浮动损益会改变可用比例。
- 新开仓窗口为计划时刻起 180 秒，重启不追补过期入场。使用单向逐仓，止损距离为两倍 ATR。股票每天检查超额仓位，只减超额部分。开仓后核对交易所端 [STOP_MARKET 条件单](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order)，按标记价触发。若保护无法确认，尝试只减仓退出并锁定新风险待核对。成交和保护是两次请求，断网或交易所故障期间无法保证及时平仓。
- 下单前保存意图。超时后按客户订单编号查询，不盲目重发。程序不接管外来仓位。检测到其他 USDT 未结订单、头寸异常、风控心跳超过 720 秒或手动停机时，阻止新开仓。独立风控只减本策略管理的仓。不要在同一保证金资产里混入手工策略。
- UTC 日初权益下降 3% 后，日内停止新开仓。峰值回撤达到 20% 时触发持续停机并尝试清仓。引擎和原有 5 分钟定时器分别检查风险。手工创建 `data/HALT` 可暂停新增风险，退出路径保留。若已触发回撤停机，不应仅删文件或重置峰值。
- `growth.reference` 只用公开行情，按已收盘的 5 分钟标记价、成交 K 线与资金费模拟四个标的。账本重算时核对前次快照，代码摘要、数量规则或旧记录变动时拒绝继续。模拟可补历史行情，与 Demo 的实际撮合和服务在线率有差别。该服务无下单功能。
- 某个标的的公开行情读取失败时，Demo 单独记录该标的的 `signal_faults`，维护已有保护单并继续检查其他标的。入场窗口内约每 15 秒重试，超过窗口后约每 5 分钟重试，只能管理已有仓位。后续新信号仍按原时刻处理。若市价单回执字段不全，先按原编号[查询订单](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Query-Order)，保留未知状态，禁止重复提交。

## 已有四标的账本的一次性升级

仅适用于从本仓库首版四标的对照升级到日线输入修复版。新建计划不需要此步骤。不要删除 `latest.json`、重置实验起点或编辑过去的信号。

1. 停止 `tradingbot-ai-shadow`，备份 `data/growth_ref` 全目录。USDT 执行进程和独立风控继续工作。
2. 在新发行目录中以运行用户执行 `/opt/tradingbot/.venv/bin/python -B -m growth.upgrade`。命令只接受指定的新旧版本，使用本地历史行情和记录过的决策，核对每个日快照和当前快照。任一字段不一致即停止。
3. 确认离线核对通过后，执行同一命令并附加 `--apply`。它保存原始快照副本，仅更新当前投影的代码摘要。历史交易、原始计划、日快照和资金记录保持不变。切换发行目录并启动对照，等待下一根完整 5 分钟 K 线，核对两组的起点和本金。若需退回旧发行版，先停对照，另存新记录并从匹配该旧版的备份恢复对照，不覆盖执行账户的账本和峰值。

## 发行与安装

在干净检出中测试和打包。Windows 和 Linux 构建均统一为 LF。发行包是白名单源码，包含 `SHA256SUMS`，不包含密钥、用户配置、虚拟环境或账本。部署时保留原始 Git 检出供回滚。

```bash
python -m pytest -q
python deploy/growth_bundle.py reports/growth.tar
```

1. 在服务器校验 tar 的 SHA-256，解压到新的只读发行目录 `/opt/tradingbot-growth/releases/<摘要前16位>`。在该目录运行 `sha256sum -c SHA256SUMS`。建立 `/opt/tradingbot-growth/current` 指向此次发行。运行用户为原有的 `tradingbot`。使用 `/opt/tradingbot/.venv` 和服务器原有的 Demo 专用 `.env`。
2. 备份原始 systemd 服务、定时器、USDT 配置、逐仓设置、风控峰值和 SQLite 一致性快照。原始 `data/portfolio.db` 由旧版持有，切换后不再写入。创建 `/opt/tradingbot/data/growth` 和 `growth_ref`，所有者为运行用户，目录允许看板穿越。只有公开投影和风控状态可供看板读取，私有账本权限为 0600。
3. 在发行目录以运行用户执行 `/opt/tradingbot/.venv/bin/python -B -m growth.demo preflight`。会使用 Demo 的订单参数测试接口，检查账户模式、USDT 空仓、无挂单、旧账本无未决订单、风控未停机。预检失败先查原因。停止旧 `tradingbot-usdt.service`，确保旧 BTC、SOL 单币进程没有运行，再依次运行 `growth.demo configure-flat` 和 `growth.demo init-flat`。前者调整三个标的的逐仓与杠杆，后者仅首次初始化。已有账本重启时不执行这两步。
4. 暂停 `tradingbot-guard.timer` 并等正在运行的旧检查结束。将 `deploy/growth/{usdt,guard,dashboard}.conf` 分别安装为 `/etc/systemd/system/tradingbot-<名称>.service.d/50-growth.conf`，另将 `tradingbot-ai-shadow.service` 安装到 `/etc/systemd/system/`。执行 `systemctl daemon-reload` 后先启动一次 `tradingbot-guard.service`。确认状态含 `asset=USDT`、原峰值及新心跳，恢复原定时器。启用并启动模拟对照，启动 USDT 服务，重启只读看板。
5. 验收第一轮真实心跳、持仓与条件单、看板的 USDT 和 USDC 视图。核实新的 5 分钟窗口收盘后四标的对照能自动推进。不要为验收制造策略外订单。

## 运行检查

```bash
cd /opt/tradingbot-growth/current
sudo -u tradingbot /opt/tradingbot/.venv/bin/python -B -m growth.demo check
systemctl status tradingbot-usdt tradingbot-ai-shadow tradingbot-guard.timer
sudo tail -n 10 /var/log/tradingbot-growth.log
sudo journalctl -u tradingbot-ai-shadow.service -n 10
```

`data/growth/book.json` 为执行账本，`dashboard.json` 为只读投影。`data/growth_ref/plan.json` 固定对照起点，`latest.json` 在第一个完整区间结算后生成。只读看板仍绑定本机 8765 端口。若 `review`、`pending`、`issues` 有条目，先核对币安 Demo 成交、保护单和当前头寸。切勿公开这些文件或命令的账户输出。

## 恢复原策略

先暂停新开仓并保留止损管理。等 Demo USDT 头寸与挂单均为空，检查没有未知订单或待核对项。持仓仍在时，不将新仓交给旧进程。保存两本新账、权益峰值及日志，再停 USDT、模拟对照和 USDT 风控定时器，禁用模拟对照的开机启动。仅移除上述三个 `50-growth.conf` 覆盖文件与新增的模拟对照单元。保留原版服务，执行 `systemctl daemon-reload`，在空仓时恢复先前的标的配置并复核。

确认原账本与 Demo 状态一致、没有停机锁定，先运行原 USDT 风控，再启动原定时器、USDT 服务及只读看板。整个过程无需重启 USDC。若回撤停机或状态不明，保持停机并人工核对，不能用旧备份覆盖最新峰值或未处理的订单。
