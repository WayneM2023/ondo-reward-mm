"""Run-scoped paper PnL and a separate actual/estimated reward ledger."""
import csv
import json
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from .market import D, decimal, utc

KINDS = {"liquidity_usdc", "volume_usdc", "oi_usdc", "activity_usdc", "season_points_balance",
         "incremental_points", "points_estimated_usd", "points_redemption_usdc"}
CLAIMS = {"pending", "claimable", "claimed", "credited", "unknown"}


def import_rewards(db, path):
    with path.open(newline="") as stream, db:
        for row in csv.DictReader(stream):
            start, end = (utc(row[key]) for key in ("period_start_utc", "period_end_utc"))
            kind, status, claim = row["kind"], row["status"], row["claim_status"]
            amount = decimal(row["amount"])
            if (not row["market"] or not row["campaign_id"] or start >= end or amount < 0
                    or kind not in KINDS or status not in {"actual", "estimated"} or claim not in CLAIMS
                    or (kind == "points_estimated_usd" and status != "estimated")):
                raise ValueError("invalid reward CSV row")
            db.execute("INSERT OR REPLACE INTO rewards VALUES (?,?,?,?,?,?,?,?)",
                       (row["market"], row["campaign_id"], start.isoformat(), end.isoformat(),
                        kind, status, claim, str(amount)))


def _tally():
    return defaultdict(lambda: D(0))


def summaries(db, run):
    if not run:
        row = db.execute("SELECT run_id FROM events WHERE kind='state' ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            raise ValueError("no paper snapshots in database")
        run = row[0]
    rows = db.execute("SELECT kind,timestamp_utc,payload FROM events WHERE run_id=? AND source='paper' ORDER BY id", (run,))
    days = defaultdict(_tally)
    markouts = defaultdict(_tally)
    previous_day = None
    opening_unrealized = D(0)
    opening_equity = None
    holding_lots = []
    last_state = None
    for kind, stamp, raw in rows:
        p = json.loads(raw)
        date = stamp[:10]
        day = days[date] if kind in {"state", "fill", "liquidity"} else None
        if kind == "state":
            if date != previous_day:
                day["opening_unrealized"] = opening_unrealized
                day["opening_equity"] = opening_equity if opening_equity is not None else D(p["equity"]) - (
                    day["realized"] + D(p["unrealized_price_pnl"]) - day["fees"] + day["rebates"])
                previous_day = date
            if last_state and last_state[:10] == date:
                elapsed = D(str((utc(stamp)-utc(last_state)).total_seconds()))
                if elapsed <= D(5):
                    day["observed_seconds"] += elapsed
            last_state = stamp
            day["samples"] += 1
            absolute = abs(D(p["inventory_usd"]))
            day["inventory_usd_sum"] += absolute
            day["peak_inventory_usd"] = max(day["peak_inventory_usd"], absolute)
            opening_unrealized = day["ending_unrealized"] = D(p["unrealized_price_pnl"])
            opening_equity = day["ending_equity"] = D(p["equity"])
        elif kind == "fill":
            day["fills"] += 1
            day["volume"] += D(p["notional"])
            day["maker_volume"] += D(p["notional"]) if p["liquidity"] == "maker" else D(0)
            for key, source in (("realized", "realized_price_pnl"), ("fees", "fee"), ("rebates", "rebate")):
                day[key] += D(p[source])
            now, remaining = utc(stamp), D(p["quantity"])
            sign = 1 if p["side"] == "buy" else -1
            while remaining and holding_lots and holding_lots[0][0] != sign:
                old_sign, size, opened = holding_lots[0]
                closed = min(size, remaining)
                day["closed_qty"] += closed
                day["holding_qty_seconds"] += closed * D(str(max(0, (now-opened).total_seconds())))
                remaining -= closed
                holding_lots[0] = (old_sign, size-closed, opened)
                if size == closed:
                    holding_lots.pop(0)
            if remaining:
                holding_lots.append((sign, remaining, now))
        elif kind == "funding":
            day = days[p["interval"][:10]]
            if p["pnl"] is None:
                day["missing_funding"] += 1
            else:
                day["funding"] += D(p["pnl"])
        elif kind == "liquidity":
            day["eligible_order_seconds"] += D(p["eligible_seconds"])
            day["notional_seconds"] += D(p["notional_seconds"])
            day[f"tier_{p['tier_bps']}_notional_seconds"] += D(p["notional_seconds"])
        elif kind == "markout" and p["markout_bps"] is not None:
            markouts[date][f"sum_{p['horizon_seconds']}"] += D(p["markout_bps"])
            markouts[date][f"n_{p['horizon_seconds']}"] += 1
    result = []
    for date, row in sorted(days.items()):
        delta = row["ending_unrealized"] - row["opening_unrealized"] if row["samples"] else None
        net = row["realized"] + delta - row["fees"] + row["rebates"] + row["funding"] if delta is not None else None
        volume, samples = row["volume"], row["samples"]
        ratio = row["maker_volume"] / volume if volume else None
        out = dict(run_id=run, date_utc=date, source="paper", realized_price_pnl=row["realized"],
                   unrealized_price_pnl_change=delta, trading_fees=row["fees"], rebates=row["rebates"],
                   estimated_net_funding=row["funding"], missing_funding_settlements=row["missing_funding"],
                   hedging_costs=D(0), net_pnl_ex_reward=net, net_pnl_ex_points=net,
                   net_pnl_incl_points=net, actual_usdc_rewards_attributed=None, estimated_points_value_attributed=None,
                   ending_equity=row["ending_equity"] if samples else None,
                   average_absolute_inventory_usd=row["inventory_usd_sum"]/samples if samples else None,
                   peak_absolute_inventory_usd=row["peak_inventory_usd"], maker_volume_ratio=ratio, fills=row["fills"],
                   volume_usd=volume, eligible_order_seconds=row["eligible_order_seconds"],
                   estimated_eligible_side_uptime=min(D(1), row["eligible_order_seconds"] /
                       (2 * row["observed_seconds"])) if row["observed_seconds"] else None,
                   estimated_notional_seconds=row["notional_seconds"],
                   return_on_opening_equity=net/row["opening_equity"] if net is not None and row["opening_equity"] else None,
                   average_closed_holding_seconds=row["holding_qty_seconds"]/row["closed_qty"] if row["closed_qty"] else None,
                   trading_cost_per_million_volume=(row["fees"]-row["rebates"])*D(1000000)/volume if volume else None)
        out.update({k: v for k, v in row.items() if k.startswith("tier_")})
        for h in (1, 5, 30, 60):
            m = markouts[date]
            out[f"average_markout_{h}s_bps"] = m[f"sum_{h}"]/m[f"n_{h}"] if m[f"n_{h}"] else None
        result.append(out)
    if not result:
        raise ValueError(f"no paper events for run {run}")
    return result


def write_report(db, run, output):
    import pandas as pd

    report = pd.DataFrame(summaries(db, run))
    rewards = pd.read_sql_query("SELECT * FROM rewards ORDER BY period_start,kind", db)
    output.parent.mkdir(parents=True, exist_ok=True)
    report.to_csv(output.with_suffix(".csv"), index=False)
    rewards.to_csv(output.with_name(output.name + "-rewards").with_suffix(".csv"), index=False)
    output.with_suffix(".html").write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Ondo MM report</title>'
        '<h1>Ondo paper PnL by UTC day</h1><p>Funding is estimated. Rewards in the separate ledger are not '
        'attributed to paper PnL.</p>' + report.to_html(index=False, escape=True, na_rep="") +
        '<h2>Reward ledger by campaign and period</h2>' + rewards.to_html(index=False, escape=True, na_rep=""))
