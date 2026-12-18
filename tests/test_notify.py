import json
from datetime import UTC, datetime, timedelta

from ondo_mm.notify import TelegramNotify, load_dotenv
from ondo_mm.runner import Runner
from test_paper import MARKET, NOW, cfg
from ondo_mm.storage import Store


class Capture:
    def __init__(self, interval=3600):
        self.messages = []
        self.enabled = True
        self.interval = interval

    def send(self, text, wait=False):
        self.messages.append(text)

    def send_photo(self, image, wait=False, caption=""):
        self.messages.append(image)


def depth(now, bid="49999", ask="50001"):
    return dict(time=now.isoformat(), bids=[[bid, "1"]], asks=[[ask, "1"]])


def test_disabled_without_credentials():
    notifier = TelegramNotify()
    assert notifier.enabled is False
    notifier.send("hi")


def test_from_env_reads_file(tmp_path, monkeypatch):
    import os
    keys = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_HEARTBEAT_MINUTES")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=t\nTELEGRAM_CHAT_ID=1\nTELEGRAM_HEARTBEAT_MINUTES=15\n",
        encoding="utf-8")
    try:
        notifier = TelegramNotify.from_env(roots=(tmp_path,))
        assert notifier.enabled is True
        assert notifier.chat_id == "1"
        assert notifier.interval == 15 * 60
    finally:
        for key in keys:
            os.environ.pop(key, None)


def test_dotenv_does_not_override_existing(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "already")
    path = tmp_path / ".env"
    path.write_text("TELEGRAM_BOT_TOKEN=from-file\n", encoding="utf-8")
    load_dotenv(path)
    assert __import__("os").environ["TELEGRAM_BOT_TOKEN"] == "already"


def test_post_sends_chat_and_swallows_errors():
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"{}"

    def opener(request, timeout):
        seen["timeout"] = timeout
        seen["body"] = json.loads(request.data)
        return Response()

    notifier = TelegramNotify("123:abc", "99", opener=opener)
    notifier._post("hello")
    assert seen["body"]["chat_id"] == "99"
    assert seen["body"]["text"] == "hello"
    assert seen["timeout"] == 8

    def broken(request, timeout):
        raise OSError("down")

    TelegramNotify("123:abc", "99", opener=broken)._post("hello")


def test_cross_day_table_matches_report_columns():
    from ondo_mm.digest import format_cross_day
    text = format_cross_day([dict(
        market="MU", trades=132, volume="7717", volume_24h="5293409", last="754.47",
        spread_bps="3.18", funding_rate="0.0001")])
    assert text.splitlines()[0] == "公开行情"
    assert "交易所24h成交额" in text and "资金费率" in text
    assert "模拟" not in text and "PnL" not in text
    assert "| MU | 132 | $7,717 | $5,293,409 | 754.47 | 3.18 bp | +1.000 bp |" in text


def test_feed_alerts_and_heartbeat(tmp_path, monkeypatch):
    store = Store(tmp_path / "n.db", MARKET.symbol, "collect")
    notify = Capture()
    runner = Runner(cfg(), MARKET, store, paper=False, notifier=notify)
    runner.message("depthBooksPerps", depth(NOW), NOW)
    runner.disconnect("Boom")
    runner.disconnect("Boom")
    later = NOW + timedelta(seconds=2)
    runner.sample(later)
    runner.message("depthBooksPerps", depth(later, "50010", "50012"), later)
    assert notify.messages == ["已收到盘口\nBTC-USD.P 中间价 50000"]
    runner.disconnect("Boom")
    runner.sample(datetime.now(UTC) + timedelta(minutes=3))
    assert notify.messages[-1] == "行情断了\nBTC-USD.P\n原因 Boom\n程序会自己重连"
    recovered = later + timedelta(minutes=4)
    runner.message("depthBooksPerps", depth(recovered, "50010", "50012"), recovered)
    assert notify.messages[-1] == "行情已恢复\nBTC-USD.P 中间价 50011"
    runner.disconnect("Boom")
    runner.sample(datetime.now(UTC) + timedelta(minutes=3))
    assert notify.messages[-1] == "行情已恢复\nBTC-USD.P 中间价 50011"
    monkeypatch.setattr("ondo_mm.digest.claim_digest", lambda *args, **kwargs: True)
    monkeypatch.setattr("ondo_mm.digest.render_mm", lambda *args, **kwargs: b"\x89PNG")
    runner._beat_books = 4
    runner.maybe_heartbeat(later)
    runner.maybe_heartbeat(later + timedelta(minutes=30))
    runner.maybe_heartbeat(later + timedelta(minutes=60))
    assert notify.messages[-1].startswith(b"\x89PNG")
    assert runner._beat_books == 0
    store.close()
