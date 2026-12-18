"""Refresh the CRCL live canvas from the local trading log. No secrets are written."""
import json
import re
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOG = ROOT / "data" / "live-crcl.log"
CANVAS = Path(r"C:\Users\chenx\.cursor\projects\c-Users-chenx-Desktop-ondo\canvases\crcl-live.canvas.tsx")
CAPITAL = 50.0
STATUS = re.compile(
    r"(\d\d:\d\d:\d\d)(?:,\d+)? CRCL mid ([\d.]+) 仓 ([-\d.]+) 均价 ([-\d.]+) 保证金 ([\d.]+) 可用 ([\d.]+) 挂单 ?(.*)$"
)
QUOTE = re.compile(r"(\d\d:\d\d:\d\d)(?:,\d+)? 挂([买卖]) ([\d.]+) @ ([\d.]+) 只减仓 (True|False)")


def _events(lines):
    rows = []
    for line in lines:
        clock = line[11:19] if len(line) >= 19 else ""
        text = line.split(" ", 2)[-1] if line[:4].isdigit() else line
        if " CRCL mid " in line:
            continue
        if "子账户 " in line or "断线保护" in line or "密钥" in line:
            continue
        if "挂买 " in line or "挂卖 " in line:
            match = QUOTE.search(line)
            if not match:
                continue
            side = "买" if match.group(2) == "买" else "卖"
            reduce_only = "，只减仓" if match.group(5) == "True" else ""
            rows.append({"time": match.group(1), "text": f"挂{side} {match.group(3)} @ {match.group(4)}{reduce_only}"})
        elif "不利达到" in line:
            rows.append({"time": clock, "text": "不利达到 12 bp，市价平仓"})
        elif "暂停挂单" in line:
            rows.append({"time": clock, "text": "暂停挂单"})
        elif "order_already_fully_filled" in line:
            rows.append({"time": clock, "text": "挂单已经全部成交"})
        elif "timestamp_too_far" in line:
            rows.append({"time": clock, "text": "请求时钟偏了，这一轮没发出去"})
        elif "接口拒绝" in line:
            rows.append({"time": clock, "text": "交易所拒绝了这一轮请求"})
        elif "循环异常" in line or "实盘已停" in line:
            rows.append({"time": clock, "text": text.strip()[:80]})
    return rows[-8:]


def _orders(lines, status):
    if status is None:
        return []
    wanted = set(status["flags"].replace(",", " ").split())
    found = {}
    for line in reversed(lines):
        if " CRCL mid " in line and line[11:19] == status["time"] and "保证金" in line:
            continue
        if " CRCL mid " in line:
            break
        match = QUOTE.search(line)
        if not match:
            continue
        side = "buy" if match.group(2) == "买" else "sell"
        if side not in wanted or side in found:
            continue
        found[side] = {
            "side": side,
            "price": match.group(4),
            "size": match.group(3),
            "reduceOnly": match.group(5) == "True",
        }
    return [found[side] for side in ("buy", "sell") if side in found]


def _status_sentence(status, stale):
    if stale:
        return "日志超过 3 分钟没有新行，右边这组数字可能停住了。"
    if status is None:
        return "还没有读到实盘状态。"
    qty = status["qty"]
    if qty == 0 and not status["flags"].strip():
        return "空仓，没有挂单。暂停或止损结束后会再挂 0.3 股。"
    if qty == 0:
        return "空仓，两边挂着大约 0.3 股。"
    side = "多" if qty > 0 else "空"
    return f"{side} {abs(qty):.1f} 股，均价 {status['entry']:.2f}。有仓只挂平仓那一边，逆向 12 bp 市价平掉。"


def snapshot():
    if not LOG.is_file():
        raise SystemExit("实盘日志还不存在")
    lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    parsed = []
    for line in lines:
        match = STATUS.search(line)
        if not match:
            continue
        parsed.append({
            "time": match.group(1),
            "mid": float(match.group(2)),
            "qty": float(match.group(3)),
            "entry": float(match.group(4)),
            "margin": float(match.group(5)),
            "available": float(match.group(6)),
            "flags": match.group(7).strip(),
        })
    status = parsed[-1] if parsed else None
    age = time.time() - LOG.stat().st_mtime
    equity = [{"t": row["time"], "v": round(row["margin"], 6)} for row in parsed if row["margin"] > 0]
    compact = []
    for point in equity:
        if compact and compact[-1]["v"] == point["v"] and compact[-1]["t"][:5] == point["t"][:5]:
            compact[-1] = point
        else:
            compact.append(point)
    return {
        "updated": status["time"] if status else datetime.now().strftime("%H:%M:%S"),
        "mid": status["mid"] if status else 0,
        "qty": status["qty"] if status else 0,
        "entry": status["entry"] if status else 0,
        "margin": status["margin"] if status else CAPITAL,
        "available": status["available"] if status else CAPITAL,
        "orders": _orders(lines, status),
        "events": _events(lines),
        "equity": compact[-48:],
        "status": _status_sentence(status, age > 180),
        "stale": age > 180,
    }


def write(payload):
    text = CANVAS.read_text(encoding="utf-8")
    start = text.find("// SNAPSHOT-START")
    end = text.find("// SNAPSHOT-END")
    if start < 0 or end < 0:
        raise SystemExit("画布里没有快照标记")
    block = "// SNAPSHOT-START\nconst SNAPSHOT: LiveSnapshot = " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n"
    updated = text[:start] + block + text[end:]
    if updated != text:
        CANVAS.write_text(updated, encoding="utf-8")
    return updated != text


def main():
    last = None
    while True:
        payload = snapshot()
        key = json.dumps({k: v for k, v in payload.items() if k != "updated"}, ensure_ascii=False, sort_keys=True)
        if key != last:
            write(payload)
            last = key
        time.sleep(4)


if __name__ == "__main__":
    main()
