"""Compare collection, passive fill economics and reward share proxies independently."""
import json
import csv
import sqlite3
import statistics
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta

from .market import D, utc
from .archive import expire
from .sessions import Sessions

TIERS = (5, 10, 25)


def connect_read(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def latest(db, kind, before=None, run=None):
    query = "SELECT timestamp_utc,payload FROM events WHERE kind=?"
    args = [kind]
    if before:
        query += " AND timestamp_utc<?"
        args.append(before.isoformat())
    if run:
        query += " AND run_id=?"
        args.append(run)
    row = db.execute(query + " ORDER BY id DESC LIMIT 1", args).fetchone()
    return (utc(row[0]), json.loads(row[1])) if row else (None, {})


def print_status(directory):
    for path in sorted(directory.glob("*.db")):
        with closing(connect_read(path)) as db:
            stamp, state = latest(db, "state")
            _, spec = latest(db, "market_spec")
            _, feed = latest(db, "feed_status")
            health_stamp, health = latest(db, "pipeline_health")
            age = (datetime.now(UTC)-stamp).total_seconds() if stamp else None
            if age is None or age > 10:
                state["ws"] = "stale_or_disconnected"
            print(json.dumps(dict(market=path.stem, latest_state_utc=stamp.isoformat() if stamp else None,
                                  state_age_seconds=age,
                                  feed_event=feed or None, spec=spec,
                                  pipeline_health=dict(health, timestamp_utc=health_stamp.isoformat()) if health_stamp else None,
                                  **{k: v for k, v in state.items()
                                  if k != "market"}), ensure_ascii=False))


def average(values):
    return statistics.mean(values) if values else None


def comparison(db, market, start, end):
    market_ticks, rates, volatility = [], [], []
    depth = defaultdict(list)
    covered = defaultdict(int)
    share_numerator, share_denominator = defaultdict(float), defaultdict(float)
    markouts = defaultdict(list)
    blocked, decisions = defaultdict(int), defaultdict(int)
    cumulative = defaultdict(lambda: D(0))
    last_states, previous_state = {}, {}
    books = public_trades = fills = 0
    public_volume = paper_volume = closed_inventory = D(0)
    inventory_samples = []
    open_seconds = eligible_seconds = observed_seconds = 0.0
    last_book = last_book_time = None
    for run, kind, stamp, raw in db.execute(
        "SELECT run_id,kind,timestamp_utc,payload FROM events WHERE timestamp_utc>=? "
        "AND timestamp_utc<? AND kind IN ('book','trade','state','fill','fill_check') ORDER BY id",
        (start.isoformat(), end.isoformat()),
    ):
        p, t = json.loads(raw), utc(stamp)
        if kind == "book":
            books += 1
            market_ticks.append(float(p["spread_bps"]))
            if p["funding_rate"] is not None:
                rates.append(float(p["funding_rate"]))
            if p["realized_volatility_bps"] is not None:
                volatility.append(p["realized_volatility_bps"])
            for row in p["depth"]:
                key = (row["side"], int(D(row["upper_bps"])))
                depth[key].append(float(row["notional"]))
                covered[key] += row["observed_to_boundary"]
            if last_book_time:
                dt = (t-last_book_time).total_seconds()
                if 0 < dt <= 5:
                    observed_seconds += dt
            last_book, last_book_time = p, t
        elif kind == "trade":
            public_trades += 1
            public_volume += D(p["price"])*D(p["size"])
        elif kind == "state":
            before = previous_state.get(run)
            if before:
                prior, old = before
                dt = (t-prior).total_seconds()
                if 0 < dt <= 5 and old["risk"] is None and p["risk"] is None:
                    open_seconds += dt
                    eligible_seconds += min(old["eligible_sides"], p["eligible_sides"]) * dt
            previous_state[run] = (t, p)
            last_states[run] = p
            inventory_samples.append(abs(float(p["inventory_usd"])))
            blocked[p["risk"] or p["halt"] or "quoting_allowed"] += 1
        elif kind == "fill":
            fills += 1
            paper_volume += D(p["notional"])
            if D(p["position_before"])* (1 if p["side"] == "buy" else -1) < 0:
                closed_inventory += min(abs(D(p["position_before"])), D(p["quantity"]))*D(p["price"])
        elif kind == "fill_check":
            decisions[p["outcome"]] += 1
    for stamp, raw in db.execute(
        "SELECT timestamp_utc,payload FROM events WHERE kind='markout' AND timestamp_utc>=? AND timestamp_utc<?",
        (start.isoformat(), (end+timedelta(seconds=70)).isoformat()),
    ):
        p = json.loads(raw)
        fill_time = utc(p.get("fill_time") or stamp)
        if start <= fill_time < end and p["markout_bps"] is not None:
            markouts[p["horizon_seconds"]].append(float(p["markout_bps"]))
    for raw, in db.execute(
        "SELECT payload FROM events WHERE kind='liquidity' AND timestamp_utc>=? AND timestamp_utc<?",
        (start.isoformat(), end.isoformat()),
    ):
        p = json.loads(raw)
        if p.get("share_proxy") is not None:
            tier = int(D(p["tier_bps"]))
            seconds = float(p["eligible_seconds"])
            share_numerator[tier] += float(p["share_proxy"])*seconds
            share_denominator[tier] += float(p["notional_seconds"])
    pnl_keys = ("realized_price_pnl", "unrealized_price_pnl", "fees", "rebates", "funding")
    for run, state in last_states.items():
        _, base = latest(db, "state", before=start, run=run)
        for key in pnl_keys:
            cumulative[key] += D(state[key]) - D(base.get(key, 0))
    net = (cumulative["realized_price_pnl"] + cumulative["unrealized_price_pnl"] - cumulative["fees"] +
           cumulative["rebates"] + cumulative["funding"]) if last_states else None
    elapsed_hours = observed_seconds/3600
    funded = any(last_states)
    row = dict(market=market, window_start_utc=start.isoformat(), window_end_utc=end.isoformat(),
               book_samples=books, observed_hours=elapsed_hours, eligible_quote_hours=open_seconds/3600,
               public_trades=public_trades, public_volume_usd=float(public_volume),
               public_trades_per_observed_hour=public_trades/elapsed_hours if elapsed_hours else None,
               public_24h_volume_last_usd=last_book["volume_24h_usd"] if last_book else None,
               median_spread_bps=statistics.median(market_ticks) if market_ticks else None,
               mean_spread_bps=average(market_ticks),
               estimated_eligible_side_uptime=eligible_seconds/(2*open_seconds) if open_seconds else None,
               eligible_side_seconds=eligible_seconds,
               mean_realized_volatility_bps=average(volatility),
               volatility_samples=len(volatility),
               mean_funding_rate_bps=average([v*10000 for v in rates]),
               funding_rate_std_bps=statistics.pstdev(rates)*10000 if len(rates)>1 else None,
               funding_rate_samples=len(rates),
               paper_fill_count=fills, paper_fills_per_quote_hour=fills/(open_seconds/3600) if open_seconds else None,
               paper_volume_usd=float(paper_volume), paper_closed_inventory_usd=float(closed_inventory),
               paper_inventory_turnover=float(closed_inventory)/average(inventory_samples) if any(inventory_samples) else None,
               paper_mean_abs_inventory_usd=average(inventory_samples), inventory_samples=len(inventory_samples),
               paper_realized_price_pnl_usd=float(cumulative["realized_price_pnl"]) if funded else None,
               paper_unrealized_change_usd=float(cumulative["unrealized_price_pnl"]) if funded else None,
               paper_trading_fees_usd=float(cumulative["fees"]) if funded else None,
               paper_fee_rebates_usd=float(cumulative["rebates"]) if funded else None,
               paper_estimated_funding_usd=float(cumulative["funding"]) if funded else None,
               paper_net_pnl_usd=float(net) if net is not None else None,
               paper_net_cost_per_million_usd=float(-net/paper_volume*D(1000000)) if paper_volume and net is not None else None,
               most_common_state=max(blocked,key=blocked.get) if blocked else "no_state",
               fill_check_counts=json.dumps(decisions, sort_keys=True))
    for h in (1,5,30):
        row[f"paper_markout_{h}s_bps"] = average(markouts[h])
        row[f"paper_markout_{h}s_count"] = len(markouts[h])
    for tier in TIERS:
        row[f"share_proxy_{tier}bps_per_100usd"] = (
            100*share_numerator[tier]/share_denominator[tier] if share_denominator[tier] else None)
        row[f"share_proxy_{tier}bps_notional_seconds"] = share_denominator[tier]
        for side in ("buy", "sell"):
            key = side, tier
            row[f"{side}_depth_{tier}bps_mean_usd"] = average(depth[key])
            row[f"{side}_depth_{tier}bps_coverage"] = covered[key]/books if books else None
    return row


def session_windows(sessions, market, start, end):
    left, current = start, sessions(market, start)
    t = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
    while t < end:
        label = sessions(market, t)
        if label != current:
            yield current, left, t
            current, left = label, t
        t += timedelta(minutes=1)
    yield current, left, end


SUM = {"book_samples", "observed_hours", "eligible_quote_hours", "eligible_side_seconds", "public_trades",
       "public_volume_usd", "paper_fill_count", "paper_volume_usd", "paper_closed_inventory_usd",
       "paper_net_pnl_usd", "paper_realized_price_pnl_usd", "paper_unrealized_change_usd",
       "paper_trading_fees_usd", "paper_fee_rebates_usd", "paper_estimated_funding_usd",
       "volatility_samples", "funding_rate_samples", "inventory_samples"}


def aggregate(records):
    result = []
    groups = defaultdict(list)
    for r in records:
        groups[r["market"], r.get("session", "all")].append(r)
    def number(row, key):
        return float(row.get(key) or 0)
    for (market, session), group in sorted(groups.items()):
        row = dict(market=market, session=session, window_start_utc=min(r["window_start_utc"] for r in group),
                   window_end_utc=max(r["window_end_utc"] for r in group))
        def total(key):
            return sum(number(r, key) for r in group)
        def weighted(key, weight):
            den = sum(number(r, weight) for r in group if r.get(key) not in ("", None))
            return sum(number(r, key)*number(r, weight) for r in group)/den if den else None
        for key in SUM:
            row[key] = total(key)
        row["median_spread_bps"] = group[0].get("median_spread_bps") if len(group) == 1 else None
        row["mean_spread_bps"] = weighted("mean_spread_bps", "book_samples")
        row["mean_realized_volatility_bps"] = weighted("mean_realized_volatility_bps", "volatility_samples")
        row["mean_funding_rate_bps"] = weighted("mean_funding_rate_bps", "funding_rate_samples")
        if row["funding_rate_samples"]:
            square = sum((number(r,"funding_rate_std_bps")**2+number(r,"mean_funding_rate_bps")**2)
                         *number(r,"funding_rate_samples") for r in group)/row["funding_rate_samples"]
            row["funding_rate_std_bps"] = max(0, square-row["mean_funding_rate_bps"]**2)**.5
        inventory = row["paper_mean_abs_inventory_usd"] = weighted("paper_mean_abs_inventory_usd", "inventory_samples")
        row["paper_inventory_turnover"] = row["paper_closed_inventory_usd"]/inventory if inventory else None
        row["public_trades_per_observed_hour"] = row["public_trades"]/row["observed_hours"] if row["observed_hours"] else None
        allowed, volume = row["eligible_quote_hours"], row["paper_volume_usd"]
        row["paper_fills_per_quote_hour"] = row["paper_fill_count"]/allowed if allowed else None
        row["estimated_eligible_side_uptime"] = row["eligible_side_seconds"]/(7200*allowed) if allowed else None
        row["paper_net_cost_per_million_usd"] = -row["paper_net_pnl_usd"]*1000000/volume if volume else None
        for h in (1,5,30):
            row[f"paper_markout_{h}s_count"] = total(f"paper_markout_{h}s_count")
            row[f"paper_markout_{h}s_bps"] = weighted(f"paper_markout_{h}s_bps", f"paper_markout_{h}s_count")
        for tier in TIERS:
            den = f"share_proxy_{tier}bps_notional_seconds"
            row[den] = total(den)
            row[f"share_proxy_{tier}bps_per_100usd"] = weighted(f"share_proxy_{tier}bps_per_100usd", den)
            for side in ("buy","sell"):
                for statistic in ("mean_usd", "coverage"):
                    k = f"{side}_depth_{tier}bps_{statistic}"
                    row[k] = weighted(k, "book_samples")
        decisions = defaultdict(int)
        for r in group:
            for k,v in json.loads(r.get("fill_check_counts") or "{}").items():
                decisions[k] += v
        row["fill_check_counts"] = json.dumps(decisions, sort_keys=True)
        result.append(row)
    return result


def write_tables(records, output, label):
    import pandas as pd

    output.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(records)
    header = "<!doctype html><meta charset=utf-8><title>Ondo market comparison</title><h1>Ondo market comparison</h1>"
    header += ("<p>Public metrics use observed intervals. Paper PnL uses end-of-window sampled marks and "
               "estimated funding. Reward share is a flat per-side/tier notional proxy, with no official weighting. "
               "Depth coverage below 100% can understate competitive depth. Blank values indicate unavailable metrics.</p>")
    fixed = [k for k in ("market","session","window_start_utc","window_end_utc","observed_hours") if k in frame]
    liquidity = [k for k in frame if any(word in k for word in ("depth_", "eligible_", "share_proxy", "spread_"))]
    trading = [k for k in frame if any(word in k for word in ("paper_", "funding_", "volatility", "public_trades", "public_volume", "fill_check"))]
    html = header
    for title, columns in (("Liquidity Efficiency",liquidity),("Trading Efficiency",trading),("Raw metrics",list(frame.columns))):
        html += f"<h2>{title}</h2>"+frame[list(dict.fromkeys(fixed+columns))].to_html(index=False,na_rep="")
    for suffix, data in ((".csv", frame.to_csv(index=False)), (".html", html)):
        target = output/("ondo-fleet-"+label+suffix)
        temporary = target.with_suffix(suffix+".tmp")
        temporary.write_text(data)
        temporary.replace(target)
        print(target)


def output_report(directory, start, end, output, label):
    records, intervals = [], []
    sessions = Sessions()
    for path in sorted(directory.glob("*.db")):
        with closing(connect_read(path)) as db:
            records.append(comparison(db, path.stem, start, end))
            for session, left, right in session_windows(sessions, path.stem, start, end):
                row = comparison(db, path.stem, left, right)
                if row["book_samples"] or row["public_trades"] or row["paper_fill_count"]:
                    intervals.append(dict(row, session=session))
    if not records:
        raise ValueError("no fleet databases")
    grouped = aggregate(intervals)
    write_tables(records, output, label)
    write_tables(grouped, output, label+"-sessions")
    return records, grouped


def cumulative(output, current=(), current_sessions=()):
    for session, today in ((False,current),(True,current_sessions)):
        records = list(today)
        pattern = "ondo-fleet-????-??-??" + ("-sessions" if session else "") + ".csv"
        for path in sorted(output.glob(pattern)):
            with path.open(newline="") as stream:
                records.extend(r for r in csv.DictReader(stream) if float(r.get("book_samples") or 0))
        write_tables(aggregate(records), output, "cumulative"+("-sessions" if session else ""))


def sweep(directory, output, now):
    day = (now-timedelta(days=1)).date()
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    for suffix in (".csv", ".html", "-sessions.csv", "-sessions.html"):
        if not (output/("ondo-fleet-"+day.isoformat()+suffix)).exists():
            output_report(directory, start, start+timedelta(days=1), output, day.isoformat())
            break
    today = now.replace(hour=0,minute=0,second=0,microsecond=0)
    current, current_sessions = output_report(directory, today, now, output, "today")
    cumulative(output, [row for row in current if row["book_samples"]], current_sessions)
    expire(directory.parent/"parquet", now)
    cutoff = now-timedelta(hours=30)
    for path in sorted(directory.glob("*.db")):
        with closing(sqlite3.connect(path, timeout=15)) as db:
            while True:
                deleted = db.execute("DELETE FROM events WHERE id IN (SELECT id FROM events "
                    "WHERE timestamp_utc<? AND kind!='market_spec' LIMIT 1000)", (cutoff.isoformat(),)).rowcount
                db.commit()
                if deleted < 1000:
                    break


def audit_initial(directory, start, end):
    """Reconstruct entry-session decisions from persisted order transitions."""
    result = {}
    for path in sorted(directory.glob("*.db")):
        with closing(connect_read(path)) as db:
            states, counts = {}, defaultdict(int)
            for kind, stamp, raw in db.execute(
                "SELECT kind,timestamp_utc,payload FROM events WHERE timestamp_utc>=? AND timestamp_utc<? "
                "AND kind IN ('order','trade','state','fill') ORDER BY id", (start.isoformat(),end.isoformat())
            ):
                value = json.loads(raw)
                if kind == "state":
                    counts["blocked_samples" if value["risk"] else "unblocked_samples"] += 1
                elif kind == "order":
                    states[value["side"]] = stamp, value
                elif kind == "fill":
                    counts["recorded_fills"] += 1
                elif kind == "trade":
                    counts["public_trades"] += 1
                    side = "buy" if value["aggressor_side"] == "sell" else "sell"
                    when, quote = states.get(side, (None, None))
                    if not quote:
                        counts["no_order_seen"] += 1
                    elif quote["status"] == "placing":
                        counts["placement_pending"] += 1
                    elif quote["status"] not in {"resting","cancel_pending"}:
                        counts["last_order_terminal"] += 1
                    elif quote["status"] == "resting" and utc(stamp) < utc(when):
                        counts["trade_older_than_logged_resting"] += 1
                    elif (side == "buy" and D(value["price"]) > D(quote["price"])
                          or side == "sell" and D(value["price"]) < D(quote["price"])):
                        counts["price_not_reached"] += 1
                    elif D(quote["price"]) == D(value["price"]) and D(value["size"]) <= D(quote["queue_ahead"]):
                        counts["displayed_queue_larger_than_print"] += 1
                    else:
                        counts["requires_historical_queue_replay"] += 1
            result[path.stem] = dict(counts)
    return result
