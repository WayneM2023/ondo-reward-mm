from pathlib import Path

import yaml

from .market import D, decimal, tier_index, utc


class Config:
    def __init__(self, strategy: Path, rewards: Path):
        self.raw = yaml.safe_load(strategy.read_text())
        self.rewards = yaml.safe_load(rewards.read_text())
        self.thresholds = tuple(decimal(row["upper_bps"]) for row in self.rewards["tiers"])
        shares = sum(decimal(row["pool_share"]) for row in self.rewards["tiers"])
        self.start = utc(self.rewards["campaign_start_utc"])
        self.end = utc(self.rewards["campaign_end_utc"])
        if (not self.thresholds or min(self.thresholds) <= 0 or
                tuple(sorted(set(self.thresholds))) != self.thresholds or shares != D(1) or self.start >= self.end):
            raise ValueError("invalid reward campaign")
        if self.raw["mode"] != "paper":
            raise ValueError("Phase 1–3 supports paper mode only")
        s = self.raw["strategy"]
        if s["quote_levels"] != 1 or s["post_only"] is not True:
            raise ValueError("one post-only quote per side is supported")
        if not 0 < self.d("strategy", "refresh_lower_bps") <= self.d("strategy", "target_distance_bps") <= self.d("strategy", "refresh_upper_bps") < 10000:
            raise ValueError("invalid quote distances")
        for group, keys in {
            "strategy": ("base_order_size_usd", "min_refresh_interval_ms"),
            "inventory": ("max_inventory_usd",),
            "risk": ("max_gross_exposure_usd", "max_order_notional_usd", "max_daily_loss_usd",
                     "max_drawdown_usd", "min_available_margin_usd", "max_abs_funding_rate",
                     "max_short_term_move_bps", "max_external_deviation_bps", "stale_book_seconds",
                     "stale_reference_seconds", "stale_funding_seconds", "volatility_window_seconds",
                     "max_consecutive_api_errors"),
            "paper": ("placement_latency_ms", "cancel_latency_ms"),
            "market_data": ("sample_seconds", "depth_levels", "contract_poll_seconds",
                            "funding_poll_seconds", "heartbeat_seconds"),
        }.items():
            for key in keys:
                if self.d(group, key) <= 0:
                    raise ValueError(f"{group}.{key} must be positive")
        self.inventory_price_skew = decimal(self.raw["inventory"].get("price_skew_bps", 0))
        self.max_adverse_bps = decimal(self.raw["inventory"].get("max_adverse_bps", 0))
        self.exit_edge_bps = decimal(self.raw["strategy"].get("exit_edge_bps", 0))
        vol = s.get("vol_quote") or {}
        self.vol_quote = bool(vol.get("enabled", False))
        self.vol_window = float(decimal(vol.get("window_seconds", 180)))
        self.vol_min = decimal(vol.get("min_bps", 8))
        self.vol_max = decimal(vol.get("max_bps", 40))
        self.vol_stop_multiple = decimal(vol.get("stop_multiple", 0))
        shift = s.get("reference_shift") or {}
        self.shift_enabled = bool(shift.get("enabled", False))
        trend = self.raw["strategy"].get("one_way_pause", {})
        self.trend_trigger = decimal(trend.get("trigger_bps", 0))
        self.trend_window = float(decimal(trend.get("window_seconds", 30)))
        self.trend_hold = float(decimal(trend.get("hold_seconds", 15)))
        if (self.inventory_price_skew < 0 or self.max_adverse_bps < 0 or self.exit_edge_bps < 0
                or self.trend_trigger < 0 or self.vol_min <= 0 or self.vol_max < self.vol_min
                or self.vol_stop_multiple < 0 or not 0 < self.vol_window < float("inf")
                or not 0 < self.trend_window < float("inf") or not 0 < self.trend_hold < float("inf")):
            raise ValueError("invalid inventory price skew, exit edge, volatility quote, or one-way pause settings")
        if self.capital <= 0 or decimal(self.raw["leverage"]) < 1:
            raise ValueError("invalid capital or leverage")
        if self.raw["risk"]["cancel_on_disconnect"] is not True or self.raw["risk"]["self_trade_prevention"] is not True:
            raise ValueError("paper disconnect cancellation and self-trade prevention must be enabled")
        if self.raw["risk"]["allow_emergency_taker_exit"]:
            raise ValueError("emergency taker execution is not implemented in Phase 1–3")
        minimum = self.raw["paper"]["min_order_notional_usd"]
        self.minimum = decimal(minimum) if minimum is not None else D(0)
        if self.minimum < 0:
            raise ValueError("invalid paper minimum notional")
        quoted = self.raw["paper"].get("maker_fee_bps")
        self.maker_fee_rate = None if quoted is None else decimal(quoted) / D(10000)
        if self.maker_fee_rate is not None and self.maker_fee_rate < 0:
            raise ValueError("invalid maker fee")
        self.referral_rebate_fraction = decimal(self.raw["paper"].get("referral_rebate_fraction", 0))
        if not 0 <= self.referral_rebate_fraction <= 1:
            raise ValueError("invalid referral rebate")
        taker_bps = self.raw["paper"].get("taker_fee_bps")
        self.taker_fee_rate = None if taker_bps is None else decimal(taker_bps) / D(10000)
        if self.taker_fee_rate is not None and self.taker_fee_rate < 0:
            raise ValueError("invalid taker fee")
        if self.max_adverse_bps and not self.taker_fee_rate:
            raise ValueError("adverse stop needs a taker fee")

    @property
    def capital(self):
        return decimal(self.raw["capital_usd"])

    def d(self, group, name):
        return decimal(self.raw[group][name])

    def campaign_tier(self, when, market, distance):
        if self.start <= when < self.end and market in self.rewards["eligible_markets"]:
            return tier_index(distance, self.thresholds)
        return None
