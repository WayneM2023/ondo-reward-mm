"""Underlying reference sessions, independent of Ondo venue status."""
from datetime import date, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

CRYPTO = {"BTC", "ETH"}
COMMODITIES = {"XAU", "XAG", "WTI"}
INDICES = {"US100", "US500"}


class Sessions:
    def __init__(self):
        import exchange_calendars as calendars
        self.cash = calendars.get_calendar("XNYS")
        self.futures = calendars.get_calendar("CMES")
        self.new_york = ZoneInfo("America/New_York")
        self.chicago = ZoneInfo("America/Chicago")

    def __call__(self, symbol, stamp):
        return self.label(symbol.split("-")[0], stamp.replace(second=0, microsecond=0))

    @lru_cache(maxsize=24000)
    def label(self, symbol, stamp):
        et = stamp.astimezone(self.new_york)
        day, minute = et.date(), et.hour*60 + et.minute
        weekday = day.weekday()
        if symbol in CRYPTO:
            return "crypto_weekend" if weekday >= 5 else "crypto_weekday"
        if symbol in COMMODITIES:
            ct = stamp.astimezone(self.chicago)
            local_minute = ct.hour*60 + ct.minute
            if ct.weekday() == 5 or (ct.weekday() == 6 and local_minute < 1020) or (
                    ct.weekday() == 4 and local_minute >= 960):
                return "weekend_closed"
            if 960 <= local_minute < 1020:
                return "futures_daily_break"
            if self.futures.is_open_on_minute(stamp):
                return "globex_open_reference"
            return "futures_holiday_closed"
        if self.cash.is_open_on_minute(stamp):
            return "cash_regular"
        if symbol not in INDICES:
            if self.cash.is_session(day):
                if 240 <= minute < 570:
                    return "equity_premarket"
                if 960 <= minute < 1200:
                    return "equity_after_hours"
                if minute < 235 and day >= date(2026,12,7):
                    return "equity_overnight"
            if (day >= date(2026,12,6) and minute >= 1260 and
                    self.cash.is_session(day+timedelta(days=1))):
                return "equity_overnight"
        if weekday >= 5 or (weekday == 4 and minute >= (960 if symbol in INDICES else 1200)):
            return "weekend_closed"
        return "cash_closed"
