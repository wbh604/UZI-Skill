"""Optional wmshare K-line adapter (contributed by JerryZhou in PR #135).

SDK is never imported or called unless the user explicitly opts in.
Phase 1 is only K lines; no implicit pagination or paid dependency.
"""
from __future__ import annotations

import importlib.util
import math
import re
from datetime import timedelta

from . import ProviderError, register
from .kline_contract import request_parameters, validate_rows
from ..market_router import parse_ticker


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _symbol(code: str, market: str) -> str:
    raw = str(code).strip().upper()
    if market == "A":
        # Reject explicitly contradictory exchange identifiers (never query a different
        # listing or an index instead of a stock). Stock/ETF symbols are the scope.
        match = re.fullmatch(r"(?:(SH|SZ|BJ)\.?)?(\d{6})(?:\.(SH|SZ|BJ))?", raw)
        if not match:
            raise ProviderError("invalid A-share code")
        prefix, digits, suffix = match.groups()
        expected = parse_ticker(digits).exchange
        if (prefix and prefix != expected) or (suffix and suffix != expected):
            raise ProviderError("A-share code/exchange mismatch or unsupported index")
        return f"{digits}.{expected}"
    if market == "H":
        match = re.fullmatch(r"(?:HK\.)?(\d{1,5})(?:\.HK)?", raw)
        if not match:
            raise ProviderError("invalid HK code")
        return match.group(1).zfill(5) + ".HK"
    raw = raw.removeprefix("US.").removesuffix(".US")
    if not re.fullmatch(r"[A-Z][A-Z0-9]*(?:[.\-_][A-Z0-9]+)?", raw):
        raise ProviderError("invalid US code")
    return "us." + raw


def _bar_limit(begin, end, period):
    """Upper bound on exchange bars, rather than a guessed 242 days/year."""
    days = (end - begin).days + 1
    if days > 5 * 366:
        raise ProviderError("wmshare maximum date range is five years")
    if period == "daily":
        limit = sum((begin + timedelta(days=i)).weekday() < 5 for i in range(days))
    elif period == "weekly":
        limit = (days + begin.weekday() + 6) // 7
    else:
        limit = (end.year - begin.year) * 12 + end.month - begin.month + 1
    if limit > 1000:
        raise ProviderError("wmshare interval may exceed 1000 bars; shorten the range or use another source")
    return max(1, limit)


class _WmshareProvider:
    name = "wmshare"
    requires_key = False
    markets = ("A", "H", "U")

    def __init__(self):
        self._client = None

    def is_available(self):
        if self._client is not None:
            return True
        try:
            return importlib.util.find_spec("wmshare") is not None
        except (ImportError, ValueError):
            return False

    def _get_client(self):
        if self._client is None:
            try:
                import wmshare
                self._client = wmshare.Client.from_env()
            except Exception as exc:
                # SDK exceptions may contain credentials or request details.
                raise ProviderError(f"wmshare unavailable: {type(exc).__name__}") from None
        return self._client

    def _fetch(self, code, market, period, start, adjust):
        period, begin, end, adjust = request_parameters(period, start, adjust, market)
        n = _bar_limit(begin, end, period)
        symbol = _symbol(code, market)
        client = self._get_client()
        try:
            df = client.kline.bars(symbol=symbol, adj=adjust or None,
                freq={"daily": "D", "weekly": "W", "monthly": "M"}[period],
                begin=begin.isoformat(), end=end.isoformat(), n=n)
            records = df.to_dict("records") if df is not None else []
        except Exception as exc:
            raise ProviderError(f"wmshare request failed: {type(exc).__name__}") from None
        if not isinstance(records, list) or len(records) > n:
            raise ProviderError("invalid wmshare row count")
        rows = []
        for rec in records:
            if not isinstance(rec, dict):
                raise ProviderError("invalid wmshare row")
            volume = _number(rec.get("volume"))
            percent = _number(rec.get("percent"))
            rows.append({
                "日期": rec.get("date"), "开盘": _number(rec.get("open")),
                "收盘": _number(rec.get("close")), "最高": _number(rec.get("high")),
                "最低": _number(rec.get("low")),
                "成交量": volume / 100 if volume is not None and market == "A" else volume,
                "成交额": _number(rec.get("amount")),
                "涨跌幅": percent * 100 if percent is not None else None,
            })
        return validate_rows(rows, begin, end)

    def fetch_kline_a(self, code, period="daily", start="20240101", adjust="qfq"):
        return self._fetch(code, "A", period, start, adjust)

    def fetch_kline_hk(self, code, period="daily", start="20240101", adjust="qfq"):
        return self._fetch(code, "H", period, start, adjust)

    def fetch_kline_us(self, code, period="daily", start="20240101", adjust="qfq"):
        return self._fetch(code, "U", period, start, adjust)


register(_WmshareProvider())
