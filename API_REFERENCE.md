# Ondo Perps API 与奖励核对

核对日期为 2026-12-09 UTC。BTC 公共 REST 及 WebSocket 以生产只读探测确认。私有端点仅按文档登记。

| 能力 | 已确认 | 依据 |
|---|---|---|
| REST / WebSocket | REST 主机 `https://api.ondoperps.xyz`。生产 WS 为 `wss://api.ondoperps.xyz/ws` | [API 文档索引](https://docs.ondoperps.xyz/llms.txt) · [WS 连接](https://docs.ondoperps.xyz/api-reference/connection/connect.md) |
| REST 鉴权 | `ONDO-KEY-ID`、`ONDO-TIMESTAMP`、`ONDO-SIGN`。用带前缀的 secret 对 timestamp、uppercase method、完整 path/query、原始 body 拼接执行 HMAC-SHA256。时间最多落后 10 秒或超前 1 秒 | [API Key](https://docs.ondoperps.xyz/api-reference/api_key_authentication.md) |
| WS 鉴权 | 公共订阅无需登录。私有订阅先发 login，可使用 JWT 或 key/time/sign。HMAC 消息为毫秒时间戳拼接 `ondo_perps_ws_login` | [WS 连接与登录](https://docs.ondoperps.xyz/api-reference/connection/connect.md) |
| 行情簿 | `depthBooksPerps` 每条更新提供市场的完整限深快照，`bids/asks` 为 `[price, quantity]`。替换整本，忽略倒序时间，断线清簿后等新快照。文档和样本均无增量序号 | [盘口订阅](https://docs.ondoperps.xyz/api-reference/public-channels/subscribe:-perps-depth-book.md) |
| 逐笔行情 | `tradesPerps`，使用 trade ID、aggressor side、价格、数量、UTC 时间。另支持 REST `GET /v1/perps/trades` | [逐笔订阅](https://docs.ondoperps.xyz/api-reference/public-channels/subscribe:-perps-trades.md) · [REST 逐笔](https://docs.ondoperps.xyz/api-reference/market-data/get-trades.md) |
| 标记价和资金费 | `markPricesPerps`、`fundingRatesPerps`，`GET /v1/perps/funding_rate_history`。BTC 每小时结算，正费率多付空收，金额按结算预言机价格计算。公开历史返回费率和实付时间，无结算预言机价 | [资金费规则](https://docs.ondoperps.xyz/funding-rates.md) · [公开费率历史](https://docs.ondoperps.xyz/api-reference/funding-rate/get-funding-rate-history.md) |
| 市场与规格 | `GET /v1/markets` → `result.perps.tradingPairs`。BTC 为 `BTC-USD.P`，tick `1 USD`，lot `0.0001 BTC`，公开基础 maker fee `0.0002`。未核实独立最小名义额。合约状态、24h 量和 index 见 `GET /v1/perps/contracts` | [市场定义](https://docs.ondoperps.xyz/api-reference/markets/get-markets.md) · [合约信息](https://docs.ondoperps.xyz/api-reference/market-data/get-contracts.md) |
| 下单及撤单 | `POST /v1/perps/orders` 支持 `postOnly`、`reduceOnly`。会立刻撮合的 post-only 返回 `post_only_has_match`。`DELETE /v1/perps/orders/{orderID}` 撤单，`DELETE /v1/perps/orders` 撤全部，可限市场 | [创建订单](https://docs.ondoperps.xyz/api-reference/orders/create-order.md) · [撤单](https://docs.ondoperps.xyz/api-reference/orders/cancel-order-by-id.md) · [撤全部](https://docs.ondoperps.xyz/api-reference/orders/cancel-all-orders.md) |
| 私有读接口 | `GET /v1/perps/balance`、`/positions`、`/orders`、`/fills`、`/funding_fees` | [余额](https://docs.ondoperps.xyz/api-reference/margin-account/get-balance.md) · [持仓](https://docs.ondoperps.xyz/api-reference/positions/get-positions.md) · [成交](https://docs.ondoperps.xyz/api-reference/fills/get-fills.md) · [已付资金费](https://docs.ondoperps.xyz/api-reference/funding-rate/get-funding-fee-payments.md) |
| 私有流和断线保护 | `ordersPerps`、`fillsPerps`、`positionsPerps`、`balancePerps`、`fundingPaymentsPerps`。Dead Man's Switch 为 `cancelAllOrdersAfterPerps`，订阅参数为 `timeout_seconds`。精确保活和账户范围在接入 Live 前须在 sandbox 核验 | [官方索引](https://docs.ondoperps.xyz/llms.txt) · [Dead Man's Switch](https://docs.ondoperps.xyz/api-reference/private-channels/subscribe:-perps-dead-mans-switch.md) |
| 限流、心跳 | WS 文档为 25 请求/秒、突发 50、32 KB 消息限制、180 秒 idle。JSON ping/pong。REST 文档支持 429，统一配额未核实。项目分别低频轮询，断开后退避重连 | [WS 连接](https://docs.ondoperps.xyz/api-reference/connection/connect.md) |
| STP、私有序号、奖励 API | 未核实撮合引擎 STP 开关或私有流缺口恢复序号。官方文档索引未找到公开或私有账户 Points、分池奖励、领取查询 API。记录为 unavailable / unverified，CSV 可录入来源已核实的账单 | [官方索引](https://docs.ondoperps.xyz/llms.txt) · [奖励页面](https://app.ondoperps.xyz/rewards) |

## 当前奖励规则

官方文档列出 Liquidity、Volume 和 Activity 三池。Activity 内容每周变动，当前 OI 是否为独立奖励不能从公开规范确认。Volume 池覆盖全部 perps，maker 和 taker 暂时同等计权，强平和 ADL 不计入。每周二 00:00 UTC 起新周期，当前按规则推导为 **12 月 8 日至 15 日 00:00 UTC**。当前奖池金额未从页面核实，`budget_usdc` 留空。$125,000 是历史数值。Season 2 兑换机制和实际价值未核实。[USDC Rewards](https://docs.ondoperps.xyz/usdc-rewards-program.md)

Liquidity 池在合资格市场之间等分。[rewards.yaml](config/rewards.yaml) 中的 20 个合资格符号全部在生产 `GET /v1/markets` 匹配，贵金属用 `XAU-USD.P`、`XAG-USD.P`。档位依序为 **[0,5]、(5,10]、(10,25] bps**，池分配 **85%、10%、5%**。mid 为订单簿中间价，距离使用未取整值。随机快照约每分钟一次，按快照中的现存挂单计分，双侧独立，奖励规则没有订单最小量或持续时长条件。正式评分为美元名义金额经指数距离衰减的概念公式，衰减系数、实际快照和完整权重未公开。纸面估计仅记录名义金额秒，不推算官方得分或美元奖励。[USDC Rewards](https://docs.ondoperps.xyz/usdc-rewards-program.md)
