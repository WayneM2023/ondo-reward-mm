# Ondo Paper 策略验证交接

验证新版在 100 U、本金 1× 的条件下，能否减少单边行情的库存损失，同时保留震荡时的成交和净收益。本任务使用 Ondo 公共行情，输出 Paper 对照报告。首轮跑 MU、CRCL、SOXL，再用同一流程比较其余市场。

## 1. 建立可比较的配置

- 从 [100 U 配置](config/strategy-100u.yaml) 开始。每市场独立本金 100 U，单边名义上限 10 U，库存上限 30 U，总敞口上限 50 U，最低可用保证金 10 U。日亏损与最大回撤阈值分别为 1 U、3 U。这些是待验证的起点。
- 新版保留 1.5 bps 库存价格偏斜和 25 bps 单边触发。基线复制同一配置，只将 `inventory.price_skew_bps` 和 `strategy.one_way_pause.trigger_bps` 改为 0，保留原库存数量偏斜。
- 为首轮准备一份 [rewards.yaml](config/rewards.yaml) 的副本，先只保留 MU-USD.P、CRCL-USD.P、SOXL-USD.P。用 Fleet 入口跑这三个非加密市场。核对各市场 tick、lot、可确认的最小单量与最小名义额，记录 10 U 单是否可用。未知限制单独标记。
- 核对奖励周期是否仍有效。费率、交易状态和行情新鲜度使用同一口径。两个版本分别保存 SQLite、Parquet 和报告，避免混用。

## 2. 采集并运行新旧对照

1. 安装 `pip install -e '.[fleet,test]'`，运行 `python -m pytest -q`。检查磁盘可用空间、归档增长率、系统时间同步和行情延迟。盘空间不足时先量化增长和保留周期，制定扩容或归档方案。
2. 优先让两套策略消费同一份已采集的行情，按接收时间推进。现有 `fleet replay` 只输出事件。要复算策略，需先接入统一的模拟时钟和事件驱动入口，并验证相同数据、配置会产生相同的成交与损益。高频样本用于判断 100 ms 级挂撤单和排队。
3. 离线策略回放就绪前，可并行跑两套 Paper Fleet。将版本分别写入独立的数据根目录，各自的 Parquet 归档也要独立。对齐双方均有新鲜行情的时间窗口，并在报告标记分别订阅可能造成的差异。

```sh
python -m ondo_mm.fleet --config config/strategy-100u.yaml \
  --rewards /path/to/shortlist-rewards.yaml \
  --directory data/experiment/new/fleet run

python -m ondo_mm.fleet --config /path/to/baseline-100u.yaml \
  --rewards /path/to/shortlist-rewards.yaml \
  --directory data/experiment/baseline/fleet run
```

## 3. 报告和验收

- 以多个独立交易日为样本，分别观察震荡、单边上涨、单边下跌。记录各市场同时成立的有效报价窗口和模拟成交样本数。
- 按市场、版本、日期和行情类型列出双边成交额、资金周转倍数（成交额 ÷ 100 U）、库存峰值、库存回落时间、最差 30 分钟净损益、亏损窗口数和连续亏损时长。
- 分列已实现价格损益、未实现价格变动、模拟结算资金费、手续费、返佣和净损益。奖励份额代理单列。短周期 Markout 如尚未加独立时间容差，应注明实际观察延迟的限制。
- 单独列出行情过期、最小单量、库存或风控导致无法报价的时长。挑出最差窗口复查触发时间、撤单生效前的成交和库存变化。
- 进入下一阶段的依据是同市场同窗口下，单边库存损失下降，并且在震荡时仍有足够成交可评价扣费后的收益。新版成交太少、行情窗口不匹配或只有单日数据时，延长验证并标记结论待定。
- 交付可复现的配置、代码提交、数据窗口与质量统计、逐市场 CSV、最差窗口案例，以及下一轮候选市场排序。实盘最小单验证是后续独立阶段。
