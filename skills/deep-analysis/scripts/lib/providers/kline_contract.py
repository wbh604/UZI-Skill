"""Strict request/response contract for explicitly selected K-line sources."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import ProviderError
from ..kline_quality import clean_kline_rows


def market_today(market: str) -> date:
    tz = {"A": "Asia/Shanghai", "H": "Asia/Hong_Kong", "U": "America/New_York"}[market]
    return datetime.now(ZoneInfo(tz)).date()


def request_parameters(period, start, adjust, market: str):
    period = str(period or "").strip().lower()
    period = {"d": "daily", "day": "daily", "w": "weekly", "week": "weekly",
              "m": "monthly", "month": "monthly"}.get(period, period)
    if period not in {"daily", "weekly", "monthly"}:
        raise ProviderError("unsupported K-line period (daily/weekly/monthly only)")
    adjust = str(adjust or "").strip().lower()
    if adjust in {"none", "nr"}:
        adjust = ""
    if adjust not in {"", "qfq", "hfq"}:
        raise ProviderError("unsupported K-line adjustment")
    raw = str(start or "").strip()
    try:
        begin = datetime.strptime(raw.replace("-", ""), "%Y%m%d").date()
    except ValueError:
        raise ProviderError("K-line requires a valid start date (YYYYMMDD or YYYY-MM-DD)") from None
    if raw not in {begin.isoformat(), begin.strftime("%Y%m%d")}:
        raise ProviderError("invalid K-line start date")
    end = market_today(market)
    if begin > end:
        raise ProviderError("K-line start date is in the future")
    return period, begin, end, adjust


def validate_rows(rows, begin: date, end: date):
    """Fail the whole attempt for invalid/duplicate/out-of-window bars, not partial data."""
    clean = clean_kline_rows(rows)
    if not clean or len(clean) != len(rows):
        raise ProviderError("empty or invalid OHLC response")
    dated = {}
    for source in clean:
        raw = source.get("日期", source.get("date", source.get("Date")))
        try:
            day = date.fromisoformat(str(raw)[:10])
        except (ValueError, TypeError):
            raise ProviderError("invalid K-line date") from None
        if not begin <= day <= end or day in dated:
            raise ProviderError("K-line dates duplicated or outside requested interval")
        dated[day] = {**source, "日期": day.isoformat()}
    return [dated[day] for day in sorted(dated)]
