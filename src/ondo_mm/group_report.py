"""Send the paper card, the three rule cards, and the Circle live card."""
import logging
import time
from pathlib import Path

from .digest import render_live, render_mm
from .live_panel import snapshot
from .notify import TelegramNotify

log = logging.getLogger("group")
ROOT = Path(__file__).resolve().parents[2]
MARKETS = ("CRCL", "NVDA", "MU", "SNDK")
PAPER_CAPTION = "做市算法 paper。BTC、CRCL、NVDA、MU 纸面做市：中间价外 4bp，有仓只减仓，不利 12bp 平仓。这是模拟，不是实盘。"
LIVE_CAPTION = "做市算法 实盘。Circle 子账户，只做 CRCL。这是实盘。"
RULES = (
    (
        "规则1",
        ROOT / "data" / "rule1",
        "做市算法 paper · 规则1。固定挂在中间价外 16bp，平仓钉在开仓价外 16bp，止损 40bp。不再用 4bp。CRCL、NVDA、MU、闪迪。这是模拟。",
        (
            "规则1。这是模拟，不是实盘，也不含 BTC。",
            "CRCL、NVDA、MU、闪迪。固定挂在中间价外 16bp。",
            "成交后平仓单留在开仓价外 16bp。止损 40bp，不再用 12bp 吃单。",
        ),
    ),
    (
        "规则2",
        ROOT / "data" / "rule2",
        "做市算法 paper · 规则2。挂单距离跟着最近 3 分钟波动，限制在 8 到 40bp。止损取 40bp 和 2 倍挂单距离中更大的一个。这是模拟。",
        (
            "规则2。这是模拟，不是实盘，也不含 BTC。",
            "CRCL、NVDA、MU、闪迪。挂单距离等于最近 3 分钟高低点，限制在 8 到 40bp。",
            "平仓距离冻结在开仓当时的宽度。止损取 40bp 和 2 倍挂单距离中更大的一个。",
        ),
    ),
    (
        "规则3",
        ROOT / "data" / "rule3",
        "做市算法 paper · 规则3。在规则2上，报价中心跟着这 3 分钟的涨跌挪，最多挪半个波动。下跌时少接买单。这是模拟。",
        (
            "规则3。这是模拟，不是实盘，也不含 BTC。",
            "规则2的波动距离之外，报价中心跟着这 3 分钟的涨跌挪，最多挪半个波动。",
            "下跌时买单更远。平仓单仍然钉在开仓价上。",
        ),
    ),
)


def silence_paper_process():
    """The paper process still has the old caption loaded. Keep its claim in the future so it does not post again."""
    path = ROOT / "data" / "digest_at"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time() + 86400 * 3650), encoding="utf-8")


def rule_pairs(folder: Path):
    found = {path.name.split("-")[0]: path for path in folder.glob("*.db")}
    labels = [name for name in MARKETS if name in found]
    labels.extend(sorted(name for name in found if name not in labels))
    return [(label, found[label]) for label in labels]


def publish(notifier):
    sent = []
    paper = notifier.send_photo(render_mm(ROOT / "data"), wait=True, caption=PAPER_CAPTION)
    sent.append(("paper", bool(paper)))
    for title, folder, caption, notes in RULES:
        pairs = rule_pairs(folder)
        image = render_mm(folder, title=f"做市算法 paper · {title}", notes=notes, pairs=pairs)
        ok = notifier.send_photo(image, wait=True, caption=caption)
        sent.append((title, bool(ok)))
    live = notifier.send_photo(render_live(snapshot()), wait=True, caption=LIVE_CAPTION)
    sent.append(("live", bool(live)))
    failed = [name for name, ok in sent if not ok]
    if failed:
        raise RuntimeError(" ".join(failed))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    silence_paper_process()
    notifier = TelegramNotify.from_env((ROOT,))
    if not notifier.enabled:
        raise SystemExit("群通知没有配置")
    minutes = notifier.interval / 60
    while True:
        try:
            publish(notifier)
            log.info("已发做市算法 paper、规则1、规则2、规则3 和实盘，下一轮 %.0f 分钟", minutes)
        except Exception as exc:
            log.warning("群发失败 %s", exc)
        time.sleep(notifier.interval)


if __name__ == "__main__":
    main()
