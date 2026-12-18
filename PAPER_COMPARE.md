# 纸面规则对比

当前阶段只跑模拟盘，用来对比几套做市规则。不要启动实盘，不要运行 `python -m ondo_mm.live_mm`。

4bp 固定挂单在低延迟模拟里止损率大约七到八成。实盘那一晚 CRCL 的 3 分钟高低点中位数大约 16bp，12bp 止损落在普通波动里面，而且吃单费率更高。所以新的三本不再使用 4bp，也不再把 12bp 当默认止损。

三本模拟使用同一组市场：CRCL、NVDA、MU、闪迪（`SNDK-USD.P`）。不加 BTC。每本本金 $1000，挂单名义大约 $100。maker 费率按 2bp，taker 按 5bp，返佣按手续费的 20%。旧的 4bp 配置仍在 `config/strategy.yaml`，作为对照，不覆盖这三本。

## 规则1

固定挂在中间价外 16bp，允许落在 12–20bp。成交之后，平仓单留在开仓价外 16bp，不跟着新的中间价重挂。价格不利达到 40bp 才吃单平仓。

配置：[strategy-rule1.yaml](config/strategy-rule1.yaml)

## 规则2

挂单距离改成最近 3 分钟的高低点，限制在 8–40bp。波动大就挂远，波动小就挂近。样本不足 1 分钟时先按 16bp。平仓距离冻结在开仓当时的宽度。止损取 40bp 和 2 倍开仓距离里更大的一个。

配置：[strategy-rule2.yaml](config/strategy-rule2.yaml)

## 规则3

在规则2上，报价中心跟着这 3 分钟的涨跌移动，最多移动半个波动。下跌时买单更远，少去接。平仓单仍然钉在开仓价上。

配置：[strategy-rule3.yaml](config/strategy-rule3.yaml)

## 启动

三条规则各用一个进程、一套数据库。不要带 BTC。

```sh
python -m ondo_mm.main --config config/strategy-rule1.yaml --db data/rule1 paper --market CRCL-USD.P --market NVDA-USD.P --market MU-USD.P --market SNDK-USD.P
python -m ondo_mm.main --config config/strategy-rule2.yaml --db data/rule2 paper --market CRCL-USD.P --market NVDA-USD.P --market MU-USD.P --market SNDK-USD.P
python -m ondo_mm.main --config config/strategy-rule3.yaml --db data/rule3 paper --market CRCL-USD.P --market NVDA-USD.P --market MU-USD.P --market SNDK-USD.P
```

停某一本时分别创建 `data/STOP_RULE1`、`data/STOP_RULE2`、`data/STOP_RULE3`。不要用 `data/STOP`，那是旧 4bp 模拟的开关。

`config/strategy-crcl-v2.yaml` 是更早的一笔 CRCL 小本金试验（报价 8–12bp，止损仍是 12bp）。它不是这三本对比的一部分。

整点卡片由 `python -m ondo_mm.group_report` 发送。标题分别是「做市算法 paper · 规则1」「规则2」「规则3」，并保留旧模拟和实盘状态卡片。实盘卡片只读已经停掉的日志，不代表在下单。
