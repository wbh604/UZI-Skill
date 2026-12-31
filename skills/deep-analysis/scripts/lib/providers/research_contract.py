"""Strict response contracts for wmshare financials / valuation providers."""
from __future__ import annotations

import math
import re

from . import ProviderError

_YEAR_RE = re.compile(r"^\d{4}$")


def _finite(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def validate_financials_contract(data):
    """Validate the normalized UZI financials shape; raise ProviderError on failure."""
    if not isinstance(data, dict):
        raise ProviderError("financials response is not a mapping")
    revenue = data.get("revenue_history")
    profit = data.get("net_profit_history")
    years = data.get("financial_years")
    if not (isinstance(revenue, list) and revenue and isinstance(profit, list) and len(profit) == len(revenue)):
        raise ProviderError("missing or misaligned revenue/net profit history")
    if not (isinstance(years, list) and len(years) == len(revenue)
            and all(isinstance(y, str) and _YEAR_RE.fullmatch(y) for y in years)):
        raise ProviderError("invalid financial_years")
    if years != sorted(years) or len(set(years)) != len(years):
        raise ProviderError("financial_years must be ascending and unique")
    for name, seq in (("revenue_history", revenue), ("net_profit_history", profit)):
        for value in seq:
            if _finite(value) is None:
                raise ProviderError(f"{name} contains a non-finite value")
    for key in ("roe_history", "gross_margin_history", "net_margin_history", "ocf_history"):
        seq = data.get(key)
        if seq is None:
            continue
        if not isinstance(seq, list) or not seq:
            raise ProviderError(f"{key} is invalid")
        if any(_finite(v) is None for v in seq):
            raise ProviderError(f"{key} contains a non-finite value")
    health = data.get("financial_health")
    if health is not None:
        if not isinstance(health, dict):
            raise ProviderError("financial_health is not a mapping")
        for key, value in health.items():
            if value is None:
                continue
            if _finite(value) is None:
                raise ProviderError(f"financial_health.{key} is not finite")
    return data


def validate_valuation_contract(data):
    """Validate normalized valuation fields; require at least one usable metric."""
    if not isinstance(data, dict):
        raise ProviderError("valuation response is not a mapping")
    usable = False
    for key in ("pe", "pb"):
        if key in data and data[key] is not None:
            if _finite(data[key]) is None:
                raise ProviderError(f"invalid {key}")
            usable = True
    for key in ("pe_quantile", "pb_quantile"):
        value = data.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ProviderError(f"invalid {key} format")
            usable = True
    history = data.get("pe_history")
    if history is not None:
        if not isinstance(history, list) or not history or len(history) > 60:
            raise ProviderError("invalid pe_history")
        if any((_finite(v) is None or float(v) <= 0) for v in history):
            raise ProviderError("pe_history contains invalid values")
    if not usable:
        raise ProviderError("empty wmshare valuation response")
    return data
