"""Hourly Telegram table of public exchange prints. No paper results."""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .market import D

ORDER = ("MU", "CRCL", "MSTR", "WTI", "BTC", "NVDA", "SOXL")
HEADER = ("市场", "成交笔数", "记录成交额", "交易所24h成交额", "最新价", "价差", "资金费率")


def _money(value, signed=False, whole=False):
    number = D(value)
    if number == 0:
        return "$0"
    magnitude = abs(number)
    if whole:
        text = f"{magnitude:,.0f}"
    elif magnitude < D("0.01"):
        text = f"{magnitude:.3f}".rstrip("0").rstrip(".")
    else:
        text = f"{magnitude:,.2f}"
    if signed:
        return f"{'+' if number > 0 else '-'}${text}"
    return f"${text}"


def _price(value):
    if value is None:
        return "—"
    number = D(value)
    if number >= 1000:
        return f"{number:,.1f}"
    return f"{number:,.2f}"


def _bps(value):
    if value is None:
        return "—"
    return f"{D(value):.2f} bp"


def _rate(value):
    if value is None:
        return "—"
    return f"{D(value) * D(10000):+.3f} bp"


def _cells(row):
    return (
        (row["market"], "text"),
        (f"{int(row['trades']):,}", "text"),
        (_money(row["volume"], whole=True), "text"),
        (_money(row["volume_24h"], whole=True) if row["volume_24h"] is not None else "—", "text"),
        (_price(row["last"]), "text"),
        (_bps(row["spread_bps"]), "text"),
        (_rate(row["funding_rate"]), "pnl"),
    )


def _tone(text):
    if text in {"$0", "—", "0"}:
        return (186, 186, 186)
    if text.startswith("+"):
        return (61, 214, 140)
    if text.startswith("-"):
        return (255, 107, 138)
    return (232, 232, 232)


def render_cross_day(rows):
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont

    font_path = next(path for path in (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
    ) if path.is_file())
    title_font = ImageFont.truetype(str(font_path), 34)
    header_font = ImageFont.truetype(str(font_path), 22)
    cell_font = ImageFont.truetype(str(font_path), 24)
    background = (18, 18, 18)
    gold = (212, 176, 109)
    line = (58, 58, 58)
    pad_x, pad_y = 28, 22
    headers = HEADER
    body = [_cells(row) for row in rows] or [tuple(("—" , "text") for _ in headers)]
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    def width(text, font):
        return probe.textlength(text, font=font)

    columns = []
    for index, header in enumerate(headers):
        widest = width(header, header_font)
        for cells in body:
            widest = max(widest, width(cells[index][0], cell_font))
        columns.append(int(widest) + 36)
    note = "成交笔数和记录成交额是今天收到的公开成交。24h 成交额、价格、价差、资金费率来自交易所盘口。"
    note_font = ImageFont.truetype(str(font_path), 18)
    table_width = max(sum(columns), int(width(note, note_font)) + 8)
    row_h = 54
    height = pad_y + 78 + row_h * (len(body) + 1) + pad_y
    image = Image.new("RGB", (table_width + pad_x * 2, height), background)
    draw = ImageDraw.Draw(image)
    draw.text((pad_x, pad_y), "公开行情", font=title_font, fill=(236, 236, 236))
    draw.text((pad_x, pad_y + 40), note, font=note_font, fill=(150, 150, 150))
    top = pad_y + 78
    x = pad_x
    for index, header in enumerate(headers):
        draw.text((x + 12, top + 12), header, font=header_font, fill=gold)
        x += columns[index]
    y = top + row_h
    draw.line((pad_x, y, pad_x + table_width, y), fill=line, width=2)
    for cells in body:
        y += 8
        x = pad_x
        for index, (text, kind) in enumerate(cells):
            color = (232, 232, 232) if kind == "text" else _tone(text)
            draw.text((x + 12, y + 8), text, font=cell_font, fill=color)
            x += columns[index]
        y += row_h - 8
        draw.line((pad_x, y, pad_x + table_width, y), fill=line, width=1)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def format_cross_day(rows):
    lines = ["公开行情", "", "| " + " | ".join(HEADER) + " |", "| " + " | ".join("---" for _ in HEADER) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(cell[0] for cell in _cells(row)) + " |")
    if len(lines) == 4:
        lines.append("| " + " | ".join("—" for _ in HEADER) + " |")
    return "\n".join(lines)


def _window(day):
    start = datetime.fromisoformat(day).replace(tzinfo=UTC)
    return start.isoformat(), (start + timedelta(days=1)).isoformat()


def _snapshot(db, day):
    start, end = _window(day)
    volume = D(0)
    count = 0
    public = "SELECT payload FROM events WHERE source='public' AND kind='trade' AND timestamp_utc>=? AND timestamp_utc<?"
    for (raw,) in db.execute(public, (start, end)):
        payload = json.loads(raw)
        count += 1
        volume += D(payload["cost"]) if payload.get("cost") is not None else D(payload["price"]) * D(payload["size"])
    book = db.execute(
        "SELECT payload FROM events WHERE source='public' AND kind='book' AND timestamp_utc>=? AND timestamp_utc<? ORDER BY id DESC LIMIT 1",
        (start, end)).fetchone()
    last = spread = rate = volume_24h = None
    if book:
        payload = json.loads(book[0])
        last = payload.get("orderbook_mid")
        spread = payload.get("spread_bps")
        rate = payload.get("funding_rate")
        volume_24h = payload.get("volume_24h_usd")
    return dict(trades=count, volume=volume, volume_24h=volume_24h, last=last, spread_bps=spread, funding_rate=rate)


def market_dbs(root: Path):
    found = {}
    btc = root / "btc_collect.db"
    if btc.is_file():
        found["BTC"] = btc
    paper = root / "paper"
    if paper.is_dir():
        for path in paper.glob("*.db"):
            found[path.name.split("-")[0]] = path
    labels = [name for name in ORDER if name in found]
    labels.extend(sorted(name for name in found if name not in ORDER))
    return [(label, found[label]) for label in labels]


def cross_day_rows(root: Path, day=None):
    import sqlite3
    day = day or datetime.now(UTC).date().isoformat()
    rows = []
    for label, path in market_dbs(root):
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as db:
            rows.append(dict(market=label, **_snapshot(db, day)))
    return rows


def cross_day_message(root: Path, day=None):
    return format_cross_day(cross_day_rows(root, day))


def _mm_book(db, label):
    latest = db.execute(
        "SELECT run_id, payload FROM events WHERE source='paper' AND kind='state' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if latest is None:
        return dict(market=label, flat=True)
    run, raw = latest
    state = json.loads(raw)
    buy = sell = D(0)
    count = 0
    for (payload,) in db.execute(
            "SELECT payload FROM events WHERE source='paper' AND kind='fill' AND run_id=?", (run,)):
        fill = json.loads(payload)
        count += 1
        cost = D(fill.get("notional") or 0)
        if fill.get("side") == "buy":
            buy += cost
        elif fill.get("side") == "sell":
            sell += cost
    inventory = D(state.get("inventory") or 0)
    if count == 0 and inventory == 0:
        return dict(market=label, flat=True)
    realized = D(state.get("realized_price_pnl") or 0)
    unrealized = D(state.get("unrealized_price_pnl") or 0)
    fees = D(state.get("fees") or 0)
    rebates = D(state.get("rebates") or 0)
    funding = D(state.get("funding") or 0)
    volume = buy + sell
    return dict(
        market=label, flat=False, count=count, buy=buy, sell=sell, volume=volume,
        realized=realized, unrealized=unrealized, fees=fees, rebates=rebates, funding=funding,
        net=realized + unrealized + funding - fees + rebates, inventory=inventory,
    )


def _fee_bps(amount, notional):
    if notional in (None, 0) or amount in (None, 0):
        return ""
    return f" ({abs(D(amount)) / D(notional) * D(10000):.2f} bp)"


def render_mm(root: Path, *, title="做市算法 paper", notes=None, pairs=None):
    import sqlite3
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont

    books = []
    for label, path in (pairs if pairs is not None else market_dbs(root)):
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as db:
            books.append(_mm_book(db, label))
    if not books:
        books = [dict(market="—", flat=True)]
    font_path = next(path for path in (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
    ) if path.is_file())
    title_font = ImageFont.truetype(str(font_path), 34)
    body_font = ImageFont.truetype(str(font_path), 22)
    background, gold, line = (18, 18, 18), (212, 176, 109), (58, 58, 58)
    pink, green, white, gray = (255, 107, 138), (61, 214, 140), (232, 232, 232), (160, 160, 160)
    header = ("市场", "成交", "成交额", "已实现", "未实现", "手续费", "返佣", "净 PnL", "持仓")
    rows = []
    for book in books:
        if book["flat"]:
            rows.append((book["market"], "无", "—", "—", "—", "—", "—", "—", "无"))
            continue
        side = "多" if book["inventory"] > 0 else "空" if book["inventory"] < 0 else "平"
        rows.append((
            book["market"],
            f"{book['count']}",
            _money(book["volume"], whole=True),
            _money(book["realized"], signed=True),
            _money(book["unrealized"], signed=True),
            _money(-book["fees"], signed=True) + _fee_bps(book["fees"], book["volume"]),
            _money(book["rebates"], signed=True) + _fee_bps(book["rebates"], book["volume"]),
            _money(book["net"], signed=True),
            f"{side} {format(abs(book['inventory']), 'f').rstrip('0').rstrip('.')}",
        ))
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    columns = []
    for index, name in enumerate(header):
        widest = probe.textlength(name, font=body_font)
        for row in rows:
            widest = max(widest, probe.textlength(row[index], font=body_font))
        columns.append(int(widest) + 28)
    if notes is None:
        notes = (
            "做市算法 paper。这是模拟，不是实盘。",
            "BTC、CRCL、NVDA、MU。中间价外 4bp，有仓只减仓，不利 12bp 平仓。",
            "只看当前这轮。没成交且没有持仓的市场不列盈亏。",
        )
    width = max(sum(columns), max(int(probe.textlength(line, font=body_font)) for line in notes) + 8)
    row_h = 48
    table_y = 68 + 30 * len(notes) + 12
    image = Image.new("RGB", (width + 56, table_y + row_h * (len(rows) + 1) + 28), background)
    draw = ImageDraw.Draw(image)
    draw.text((28, 22), title, font=title_font, fill=white)
    for index, note in enumerate(notes):
        draw.text((28, 68 + 30 * index), note, font=body_font, fill=gray)
    y = table_y
    x = 28
    for index, name in enumerate(header):
        draw.text((x + 8, y + 10), name, font=body_font, fill=gold)
        x += columns[index]
    y += row_h
    draw.line((28, y, 28 + width, y), fill=line, width=2)
    for row in rows:
        x = 28
        for index, text in enumerate(row):
            if text in {"—", "无"}:
                color = gray
            elif text.startswith("+"):
                color = green
            elif text.startswith("-"):
                color = pink
            else:
                color = white
            draw.text((x + 8, y + 12), text, font=body_font, fill=color)
            x += columns[index]
        y += row_h
        draw.line((28, y, 28 + width, y), fill=line, width=1)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def render_live(snapshot):
    """Circle subaccount card. snapshot comes from the local live log."""
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont

    font_path = next(path for path in (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
    ) if path.is_file())
    title_font = ImageFont.truetype(str(font_path), 34)
    body_font = ImageFont.truetype(str(font_path), 22)
    background, gold, line = (18, 18, 18), (212, 176, 109), (58, 58, 58)
    pink, green, white, gray = (255, 107, 138), (61, 214, 140), (232, 232, 232), (160, 160, 160)
    margin = D(str(snapshot["margin"]))
    pnl = margin - D(50)
    qty = D(str(snapshot["qty"]))
    if qty > 0:
        position = f"多 {format(qty, 'f').rstrip('0').rstrip('.')}"
    elif qty < 0:
        position = f"空 {format(abs(qty), 'f').rstrip('0').rstrip('.')}"
    else:
        position = "空仓"
    if qty != 0 and snapshot.get("entry"):
        position += f" @ {_price(snapshot['entry'])}"
    quotes = snapshot.get("orders") or []
    if quotes:
        working = "  ".join(
            f"{'买' if order['side'] == 'buy' else '卖'} {order['size']} @ {order['price']}"
            + (" 只减仓" if order.get("reduceOnly") else "")
            for order in quotes
        )
    else:
        working = "无"
    notes = (
        "做市算法 实盘。Circle 子账户，只做 CRCL。这是实盘，不是 paper。",
        "每笔 0.3 股，中间价外 4bp，有仓只减仓，不利 12bp 平仓。",
        f"日志 {snapshot.get('updated') or '—'} 北京时间。{snapshot.get('status') or ''}",
    )
    rows = (
        ("保证金", _money(margin)),
        ("相对 50 美元", _money(pnl, signed=True)),
        ("中间价", _price(snapshot.get("mid"))),
        ("持仓", position),
        ("挂单", working),
    )
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    label_w = max(int(probe.textlength(name, font=body_font)) for name, _ in rows) + 36
    value_w = max(int(probe.textlength(value, font=body_font)) for _, value in rows) + 36
    width = max(label_w + value_w, max(int(probe.textlength(note, font=body_font)) for note in notes) + 8)
    row_h = 48
    table_y = 68 + 30 * len(notes) + 12
    image = Image.new("RGB", (width + 56, table_y + row_h * (len(rows) + 1) + 28), background)
    draw = ImageDraw.Draw(image)
    draw.text((28, 22), "做市算法 实盘", font=title_font, fill=white)
    for index, note in enumerate(notes):
        draw.text((28, 68 + 30 * index), note, font=body_font, fill=gray)
    y = table_y
    draw.text((36, y + 10), "项目", font=body_font, fill=gold)
    draw.text((28 + label_w + 8, y + 10), "数值", font=body_font, fill=gold)
    y += row_h
    draw.line((28, y, 28 + width, y), fill=line, width=2)
    for name, value in rows:
        if value.startswith("+"):
            color = green
        elif value.startswith("-"):
            color = pink
        else:
            color = white
        draw.text((36, y + 12), name, font=body_font, fill=white)
        draw.text((28 + label_w + 8, y + 12), value, font=body_font, fill=color)
        y += row_h
        draw.line((28, y, 28 + width, y), fill=line, width=1)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def claim_digest(path: Path, now, interval):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        last = float(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = 0
    stamp = now.timestamp()
    if stamp - last < interval:
        return False
    path.write_text(str(stamp), encoding="utf-8")
    return True
