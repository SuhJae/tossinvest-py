"""Rate-limit groups, the documented TPS table, and the KST peak-window schedule.

Each API endpoint belongs to exactly one :class:`RateLimitGroup`; the server limits
requests per ``client_id × group``. The documented TPS is a ceiling. During the
09:00:00-09:10:00 KST morning peak window the ``ORDER`` and ``ORDER_INFO`` groups
drop from 6 to 3.
"""

from __future__ import annotations

from datetime import datetime, time
from enum import Enum
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")

# The morning peak window, in KST wall-clock time: [09:00:00, 09:10:00).
_PEAK_START = time(9, 0, 0)
_PEAK_END = time(9, 10, 0)


class RateLimitGroup(Enum):
    """A rate-limit group. Each endpoint maps to exactly one group."""

    AUTH = "AUTH"
    ACCOUNT = "ACCOUNT"
    ASSET = "ASSET"
    STOCK = "STOCK"
    MARKET_INFO = "MARKET_INFO"
    MARKET_DATA = "MARKET_DATA"
    MARKET_DATA_CHART = "MARKET_DATA_CHART"
    ORDER = "ORDER"
    ORDER_HISTORY = "ORDER_HISTORY"
    ORDER_INFO = "ORDER_INFO"

    @property
    def base_tps(self) -> int:
        """The documented baseline requests-per-second for this group."""
        return _BASE_TPS[self]

    @property
    def peak_tps(self) -> int:
        """The reduced rps during the peak window (== :attr:`base_tps` if no window)."""
        if self.has_peak_window:
            return 3
        return self.base_tps

    @property
    def has_peak_window(self) -> bool:
        """Whether this group's limit is reduced during the morning peak window."""
        return self in (RateLimitGroup.ORDER, RateLimitGroup.ORDER_INFO)


# Documented TPS table (DESIGN.md §0).
_BASE_TPS: dict[RateLimitGroup, int] = {
    RateLimitGroup.AUTH: 5,
    RateLimitGroup.ACCOUNT: 1,
    RateLimitGroup.ASSET: 5,
    RateLimitGroup.STOCK: 5,
    RateLimitGroup.MARKET_INFO: 3,
    RateLimitGroup.MARKET_DATA: 10,
    RateLimitGroup.MARKET_DATA_CHART: 5,
    RateLimitGroup.ORDER: 6,
    RateLimitGroup.ORDER_HISTORY: 5,
    RateLimitGroup.ORDER_INFO: 6,
}


def is_morning_peak(now_kst: time) -> bool:
    """``True`` during the 09:00:00-09:10:00 KST morning peak window."""
    return _PEAK_START <= now_kst < _PEAK_END


def now_kst() -> time:
    """The current wall-clock time in the KST timezone."""
    return datetime.now(KST).timetz().replace(tzinfo=None)


def effective_tps(group: RateLimitGroup, now_kst: time) -> int:
    """The effective TPS at a given KST wall-clock time (applies the peak window)."""
    if group.has_peak_window and is_morning_peak(now_kst):
        return group.peak_tps
    return group.base_tps
