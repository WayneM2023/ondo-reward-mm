# Ondo Incentive-driven Market Maker V1

独立的 Phase 1–3 项目。生产公共行情采集和单市场纸面做市使用相同的订单簿与策略参数。默认纸面模式。当前只对比模拟盘，不要启动实盘。规则和启动方式见 [纸面规则对比](PAPER_COMPARE.md)。

## 安装与使用

在仓库根目录运行，Python 3.11+。仓库中的策略 YAML 是 Paper 模拟配置。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest -q

ondo-mm collect --seconds 60
ondo-mm paper --seconds 120
ondo-mm paper
ondo-mm report --output data/ondo-mm-daily
```

省略子命令等同于 `paper`。默认数据库为 `data/ondo_mm.db`。每次运行生成独立 run ID 和新的模拟账户；`report --run ID` 可选历史纸面运行。实时报价和风险原因通过 JSON 日志输出。公开数据标记为 `public`，模拟数据为 `paper`。CSV 和 HTML 按 UTC 交易日生成。首次运行需要访问 Ondo 公共网络。

按 **Ctrl+C** 或发 **SIGTERM** 停止运行并写盘。如果希望临时停止纸面报价并继续观测，创建 **`data/STOP`**，移除后可恢复报价，已触发的最大回撤锁继续有效。纸面进程停止时关闭模拟订单，保留模拟库存记录。

## 配置

- [strategy.yaml](config/strategy.yaml) 设置市场、资本、杠杆、4 bps 目标、3 至 5 bps 保留范围、下单量和各项风控阈值。以市场 REST 返回的 tick、lot 和公开 maker rate 校验或计算纸面订单。独立最小名义额暂未验证，可设纸面最低值进行敏感度测试。
- [rewards.yaml](config/rewards.yaml) 独立设置周期、市场、档位和奖池。周期过期后保留市场采集，停止将订单标为该期的奖励代理样本。预算及官方评分参数未核实，配置为空。
- 高库存时减少加仓方向的订单量，预占挂单和撤单待确认剩余数量，同时约束单笔、总名义敞口及保证金。固定价参考公开盘口，纸面奖励估计使用加上模拟已挂报价的盘口中间价。盘口、外部参考价、Funding 数据新鲜度或连接不达标时暂停报价。当前仅允许 Crypto 市场生成纸面报价，股票的交易时段与节假日验证留待后续。
- 公共盘口的竞争深度写入 SQLite，每区间附带订阅深度是否到达边界。行情中的外部/预言机字段取自生产 WS 实际响应，未提供时保留空值并阻止纸面报价。

## 库存偏斜与单边暂停

- 双边报价以 4 bps 为起点，价格偏斜随库存占上限的比例增加。默认每侧最多调整 1.5 bps，报价保留在 3–5 bps 范围内，并遵守 tick 和 post-only。持有多头时，买价往外移、卖价往盘口靠。持有空头时反向处理。已有挂单越过调整后的保留区间才撤换。
- 单边规则使用过去 30 秒内已收到的新鲜盘口，中间价相对最早样本变动达到 25 bps 时触发。至少要有 15 秒的盘口历史。下跌暂停买单，只允许卖出已有多头。上涨暂停卖单，只允许买回已有空头。减仓单量以当前库存为上限，空仓时暂停报价。原有全停风控仍优先。
- 最近一次触发后至少等待 15 秒，且收到未达触发阈值的新鲜盘口，才恢复双边报价。断线清空趋势计算窗口，已触发的暂停等新盘口重新积累后再判断。待撤单可能在撤单生效前成交。
- 这些是初始模拟参数，可按市场分别验证。将 `inventory.price_skew_bps` 和 `strategy.one_way_pause.trigger_bps` 设为 0，即可用原 4 bps 和库存尺寸偏斜作为对照。状态记录包含 `trend_paused_side`。

[100 U 验证与部署 Agent 交接](AGENT_HANDOFF.md)

## 模型和报告边界

- 模拟订单用配置延迟进入簿，按显示的同价队列和后续公开成交量估计部分成交。盘口触价或挂单消失不会自行生成成交。模拟订单不改变真实成交路径，隐藏量、实际排队、跨频道延迟和断线期间成交无法还原。断线会关闭模拟挂单。名义风险约束在下单和重新估价时检查，急剧跳价和撤单途中成交仍可让市值被动越限。
- 纸面价格 PnL 分开记录已实现和未实现变动，费用和返佣按模拟成交计算。资金费使用公开已结算的费率及最近可用的结算前预言机价估算，缺价单列。Markout 使用目标秒数后第一条足够近的有效盘口快照。
- 有效区间、持续时间和名义金额秒是公开订阅和假设订单得出的代理指标，与官方随机快照得分分开。没有积分价值、返利率或真实奖励被计入纸面 PnL。
- 可运行 `ondo-mm import-rewards confirmed-rewards.csv` 手动导入周期记录。列为 `market,campaign_id,period_start_utc,period_end_utc,kind,status,claim_status,amount`。支持 liquidity_usdc、volume_usdc、oi_usdc、activity_usdc、season_points_balance、incremental_points、points_estimated_usd、points_redemption_usdc；status 为 actual 或 estimated。相同市场、周期、类型和状态的记录以最新导入值为准。报表将账单独立导出，避免把真实账户的奖励归到模拟订单。
- 纸面暴露上限与报表是模拟验证，真实交易前仍需实现账户级账单对账、支持跨日或中断恢复、私有订阅状态恢复、领取及同周期积分 KPI。

## 下一阶段

1. 按 [API 核对表](API_REFERENCE.md) 实现鉴权和只读账户快照，对账私有事件与 REST，核实账户适用的费率、下单最小量、交易时段和 STP 能力。
2. 在 sandbox 验证 submit/cancel/partial fill 竞态、不明响应恢复、Dead Man's Switch 作用范围、保证金预算及限额。真实适配器使用单独的环境凭证，落盘订单前写 client ID，确认旧订单终态后才允许替换。
3. 把已核实的账户 USD 奖励、兑换和积分按同周期对账，补充真实 PnL、Points 成本、Kill Switch 告警和部署检查，再由用户明确授权启动真实交易。

## 全市场纸面对比

```sh
python -m pip install -e '.[fleet,test]'
python -m ondo_mm.fleet run
python -m ondo_mm.fleet status
python -m ondo_mm.fleet report --hours 1 --output data/reports
python -m ondo_mm.fleet report --day 2026-12-09 --output data/reports
```

每个合资格市场有独立的 SQLite、库存、资金费及 PnL。每次进程启动生成新 run，纸面本金分别为 $1,000，市场之间不共享模拟保证金。上限和报价继续读取 strategy.yaml。启动时从公共市场列表获取 tick、lot 和 maker 费率。公开规范未提供可确认的独立最小订单限制，状态显示 unavailable。盘口保留最优价与三个区间的双侧竞争深度；报告包含订阅深度到达各档边界的比例。为节省磁盘，fleet 不持久化完整 L2 快照。

20 个市场全天尝试 Paper 报价。标的时段只作统计标签，Ondo 停市、reduce-only、行情/参考价过期、资金费和风控限制仍优先。市场分成加密工作日/周末、美股与 ETF 常规/盘前/盘后/隔夜/休市、现金指数常规/休市及商品 Globex 参考开盘/休市。商品使用 CMES 假日日历和 16:00–17:00 芝加哥时间参考休市，可能与具体产品的节日安排不同。股票采用美国东部时间，隔夜标签遵循 Nasdaq 自 2026-12-06 开始的 23/5 参考时段。标签不代表数据提供方一定在该时段有最新报价。

奖励代理按每侧、每档的模拟报价金额占可见竞争深度加该报价金额之和估算，并按 $100 挂单金额归一。仅当订阅深度可覆盖到该档边界时才报告该代理值。分母是该市场该侧该档的可见报价，不是整个计划奖池。真实随机快照和指数衰减未知，报表避免将代理值折为 USDC。逐笔成交量和频率来自观察窗口，另列交易所滚动 24 小时量。净磨损以负的纸面净 PnL 除以模拟成交额计算，零成交时留空。盘外公共数据与纸面允许报价时长有各自分母。

### Linux systemd 部署示例

- `ondo-reward-mm-fleet.service` 用于持续运行 Fleet。示例配置位于 `/opt/ondo-reward-mm-fleet/config`，数据库位于 `/var/lib/ondo-mm-fleet/data/fleet`。
- `ondo-reward-mm-fleet-report.timer` 每小时第 15 分触发。UTC 00:15 后生成上一 UTC 日的 CSV 和 HTML，位于 `/var/lib/ondo-mm-fleet/reports`。逐条 SQLite 事件保留约 30 小时，日报归档保留。每小时同时刷新 today 和 cumulative 系列，sessions 后缀按标的时段分组。累计值按原始样本数、费用和分母加权。跨区间累计不把分段中位数平均，改列加权均值。报告中的奖励统计使用已核实的 YAML 周期，届满需更新配置。
- 服务器上运行 `sudo journalctl -u ondo-reward-mm-fleet.service -f` 看实时日志，运行 `sudo systemctl stop ondo-reward-mm-fleet.service` 停止 fleet。

```sh
sudo /opt/ondo-reward-mm-fleet/.venv/bin/python -m ondo_mm.fleet \
  --directory /var/lib/ondo-mm-fleet/data/fleet status
sudo /opt/ondo-reward-mm-fleet/.venv/bin/python -m ondo_mm.fleet \
  --directory /var/lib/ondo-mm-fleet/data/fleet report --hours 1 --output /tmp/ondo-fleet-report
sudo ls -lh /var/lib/ondo-mm-fleet/reports
```

### Parquet 和成交诊断

- systemd 示例将归档保存到 `/var/lib/ondo-mm-fleet/data/parquet/YYYY-MM-DD/HH/`，UTC 分区、ZSTD 压缩，按分钟落盘。保存每个市场每秒首个处理到的完整订阅盘口、每笔去重公开成交，以及抽样参考价和资金费率。保留目标为 7 天。1 秒盘口间隔可用于历史回放，无法精确复现亚秒排队或订单刷新。
- 更新前 SQLite 的历史摘要和公开成交补存为 `legacy_book` 和 `legacy_trade`。摘要只有当时保留的 L1、深度分档和统计；旧成交的接收时间不可恢复，回放排序键沿用成交时间。
- 每笔公开成交附上模型决策原因，例如未触价、挂单延迟、队列未耗尽、低于一个 lot、撤单已生效或模拟成交。100 ms 挂单和撤单延迟由独立的 50 ms 检查执行，实际生效时间受事件循环调度影响。
- 日报 HTML 分为 Liquidity Efficiency、Trading Efficiency 和原始指标。窗口内没成交时，单位成交磨损留空。分时段 PnL 按该窗口内的纸面状态快照变动归因。费用/资金费继续单列。时段标签的依据见 [Nasdaq 23/5](https://www.nasdaq.com/23-5-trading) 和 [CME 日历](https://www.cmegroup.com/trading-hours)。

```sh
sudo /opt/ondo-reward-mm-fleet/.venv/bin/python -m ondo_mm.fleet \
  --directory /var/lib/ondo-mm-fleet/data/fleet replay --market NVDA-USD.P \
  --start "$REPLAY_START_UTC" --end "$REPLAY_END_UTC"
```

### 行情链路和监控

Fleet 的公共 WS 在独立接收线程中运行，使用四条连接，每条五个市场。每市场一个异步任务持有内存订单簿，待处理盘口只保留最新完整快照，成交走独立的有序通道。SQLite 批量提交和 Parquet 文件写入在行情事件循环之外运行。档案按实际收到和处理的事件采样，缺帧时不补造盘口。

`status` 的 `pipeline_health` 按约一分钟更新，包含逐市场队列大小、盘口替换次数、SQLite 待写数量、健康盘口覆盖率，以及接收、排队、处理和事件循环延迟的 P50/P95/P99。受上游时间戳和本机时钟偏差影响，接收延迟是发送到应用收件时间差。
