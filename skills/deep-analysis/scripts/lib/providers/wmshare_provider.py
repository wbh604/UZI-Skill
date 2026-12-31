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
from .research_contract import validate_financials_contract, validate_valuation_contract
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

    # ── Phase 2: 财务 / 估值（仅 opt-in 时调用） ──────────────────────────
    def _indicator_rows(self, code, market):
        symbol = _symbol(code, market)
        client = self._get_client()
        try:
            frame = client.statements.indicators(symbol=symbol, years=6, period="annual")
            records = frame.to_dict("records") if frame is not None else []
        except Exception as exc:
            raise ProviderError(f"wmshare request failed: {type(exc).__name__}") from None
        if not isinstance(records, list) or not records:
            raise ProviderError("empty wmshare financial indicators")
        numeric, raw = {}, {}
        for rec in records:
            if not isinstance(rec, dict):
                continue
            key = str(rec.get("k") or "").strip()
            vals = rec.get("vals")
            if not key or not isinstance(vals, dict):
                continue
            raw[key] = vals
            series = {}
            for year, value in vals.items():
                ys = str(year).strip()
                if len(ys) == 4 and ys.isdigit():
                    number = _number(value)
                    if number is not None:
                        series[ys] = number
            if series:
                numeric[key] = series
        if not numeric:
            raise ProviderError("wmshare financial indicators contain no numeric series")
        return numeric, raw

    def _fetch_financials(self, code, market):
        symbol_code = code
        numeric, raw = self._indicator_rows(symbol_code, market)

        def pick(*keys):
            for key in keys:
                if numeric.get(key):
                    return numeric[key]
            return {}

        def last_of(key):
            series = numeric.get(key) or {}
            for year in sorted(series, reverse=True):
                return series[year]
            return None

        def scaled_history(series, mult):
            values = [round(series[y] * mult, 2) for y in sorted(series)]
            return values or None

        revenue_map = pick("totalOperatingIncome", "operateIncome", "totalRevenue")
        profit_map = pick("netProfitAttributabletoParentCompanyShareholders", "netProfit", "netIncome")
        common_years = sorted(set(revenue_map) & set(profit_map))
        if not common_years:
            raise ProviderError("wmshare indicators missing revenue/net profit history")
        years = common_years[-6:]
        revenue_history = [round(revenue_map[y] / 1e8, 2) for y in years]
        net_profit_history = [round(profit_map[y] / 1e8, 2) for y in years]

        out = {
            "revenue_history": revenue_history,
            "net_profit_history": net_profit_history,
            "financial_years": years,
            "financial_period": f"{years[-1]}-12-31",
            "financial_basis": "annual",
            "_wmshare_source": "statements.indicators",
        }

        roe_hist = scaled_history(numeric.get("roe") or {}, 100)
        if roe_hist:
            out["roe_history"] = roe_hist
        gross_hist = scaled_history(numeric.get("grossProfitRatio") or {}, 100)
        if gross_hist:
            out["gross_margin_history"] = gross_hist
        net_hist = scaled_history(numeric.get("netProfitRatio") or {}, 100)
        if net_hist:
            out["net_margin_history"] = net_hist

        roe_last = last_of("roe")
        if roe_last is not None:
            out["roe"] = f"{roe_last * 100:.1f}%"
        gross_last = last_of("grossProfitRatio")
        if gross_last is not None:
            out["gross_margin"] = f"{gross_last * 100:.1f}%"
        net_last = last_of("netProfitRatio")
        if net_last is not None:
            out["net_margin"] = f"{net_last * 100:.1f}%"
        roic_last = last_of("roic")
        if roic_last is not None:
            out["roic"] = f"{roic_last:.1f}%"

        eps_last = last_of("basicEps")
        if eps_last is None:
            eps_last = last_of("dilutedEps")
        if eps_last is not None:
            out["eps"] = round(eps_last, 3)
        bps_last = last_of("bps")
        if bps_last is not None:
            out["bps"] = round(bps_last, 2)
        currency_vals = raw.get("currency") or raw.get("currencyName") or {}
        if isinstance(currency_vals, dict) and currency_vals:
            latest_year = sorted(str(k) for k in currency_vals)[-1]
            currency = currency_vals.get(latest_year)
            if currency:
                out["currency"] = str(currency)

        health = {}
        debt_last = last_of("debtAssetRatio")
        debt_pct = debt_last * 100 if debt_last is not None else None
        if debt_pct is not None:
            health["debt_ratio"] = round(debt_pct, 1)
        current_last = last_of("currentRatio")
        if current_last is None:
            current_last = last_of("ld")
        if current_last is not None:
            health["current_ratio"] = round(current_last, 2)
        if roic_last is not None:
            health["roic"] = round(roic_last, 2)
        if net_last is not None:
            health["net_margin_pct"] = round(net_last * 100, 1)

        asset_tr_last = last_of("totalAssetTr")
        if net_last is not None and asset_tr_last is not None and debt_pct is not None and debt_pct < 100:
            asset_turnover = asset_tr_last * 100  # wmshare stores times/100
            equity_multiplier = 100.0 / (100.0 - debt_pct)
            net_margin_pct = net_last * 100
            out["dupont"] = {
                "net_margin_pct": round(net_margin_pct, 2),
                "asset_turnover": round(asset_turnover, 3),
                "equity_multiplier": round(equity_multiplier, 2),
                "roe_reconstructed_pct": round(net_margin_pct * asset_turnover * equity_multiplier, 2),
                "roe_quality": (
                    "leverage_driven" if (equity_multiplier >= 2.5 and net_margin_pct < 10)
                    else "margin_driven" if net_margin_pct >= 15
                    else "balanced"
                ),
            }

        ocf_map = numeric.get("netCashFlowfromOperatingActivities") or {}
        if ocf_map:
            ocf_hist = [round(ocf_map[y] / 1e8, 2) for y in sorted(ocf_map)]
            if ocf_hist:
                out["ocf"] = f"{ocf_hist[-1]:.1f}亿"
                out["operating_cash_flow"] = out["ocf"]
                out["operating_cash_flow_yi"] = round(ocf_hist[-1], 2)
                out["ocf_history"] = ocf_hist[-6:]
                if net_profit_history[-1]:
                    ratio = round(ocf_hist[-1] / net_profit_history[-1], 2)
                    out["ocf_to_net_income_ratio"] = ratio
                    health["ocf_to_net_income_ratio"] = ratio
                    health["fcf_margin"] = round(ratio * 100, 1)

        if health:
            out["financial_health"] = health

        if len(revenue_history) >= 2 and revenue_history[-2]:
            growth = (revenue_history[-1] - revenue_history[-2]) / revenue_history[-2] * 100
            out["revenue_growth_yoy"] = round(growth, 2)
            out["revenue_growth"] = f"{growth:+.1f}%"
            out["revenue_growth_period"] = years[-1]
            out["revenue_growth_basis"] = "annual_yoy"
            out["revenue_growth_source"] = "wmshare:statements.indicators"
        if len(net_profit_history) >= 2 and net_profit_history[-2]:
            growth = (net_profit_history[-1] - net_profit_history[-2]) / net_profit_history[-2] * 100
            out["net_profit_growth_yoy"] = round(growth, 2)
            out["net_profit_growth"] = f"{growth:+.1f}%"
            out["profit_growth"] = f"{growth:.1f}%"
            out["net_profit_growth_period"] = years[-1]
            out["net_profit_growth_basis"] = "annual_yoy"
            out["net_profit_growth_source"] = "wmshare:statements.indicators"

        return validate_financials_contract(out)

    def fetch_financials_a(self, code):
        return self._fetch_financials(code, "A")

    def fetch_financials_hk(self, code):
        return self._fetch_financials(code, "H")

    def fetch_financials_us(self, code):
        return self._fetch_financials(code, "U")

    def _fetch_valuation(self, code, market):
        symbol = _symbol(code, market)
        client = self._get_client()
        fields = (
            ("pe", "$PE_TTM_LAST"),
            ("pb", "$PB_LAST"),
            ("pe_pct", "$PCT_PE_TTM_5Y_LAST"),
            ("pb_pct", "$PCT_PB_TTM_5Y_LAST"),
        )
        values = {}
        for field, metric in fields:
            try:
                values[field] = client.indicator.get(symbol, metric)
            except Exception as exc:
                raise ProviderError(f"wmshare valuation request failed: {type(exc).__name__}") from None

        out = {}
        pe = _number(values.get("pe"))
        pb = _number(values.get("pb"))
        pe_pct = _number(values.get("pe_pct"))
        pb_pct = _number(values.get("pb_pct"))
        if pe is not None:
            out["pe"] = str(pe)
        if pb is not None:
            out["pb"] = str(pb)
        if pe_pct is not None and 0 <= pe_pct <= 1:
            out["pe_quantile"] = f"5 年 {pe_pct * 100:.0f} 分位"
        if pb_pct is not None and 0 <= pb_pct <= 1:
            out["pb_quantile"] = f"{pb_pct * 100:.0f}%"
        if market == "A":
            try:
                history = client.valuation.hist_stats(symbol, "pe", "5y")
                series = (history.get("data") or {}).get("series") if isinstance(history, dict) else None
                values_hist = []
                if hasattr(series, "to_dict"):
                    for rec in series.to_dict("records"):
                        value = _number(rec.get("value"))
                        if value is not None and value > 0:
                            values_hist.append(round(value, 2))
                elif isinstance(series, list):
                    for rec in series:
                        value = _number(rec.get("value") if isinstance(rec, dict) else rec)
                        if value is not None and value > 0:
                            values_hist.append(round(value, 2))
                if len(values_hist) >= 2:
                    step = max(1, len(values_hist) // 60)
                    out["pe_history"] = values_hist[::step][:60]
            except Exception:
                pass
        out["_valuation_source"] = "wmshare:indicator.get"
        return validate_valuation_contract(out)

    def fetch_valuation_a(self, code):
        return self._fetch_valuation(code, "A")

    def fetch_valuation_hk(self, code):
        return self._fetch_valuation(code, "H")

    def fetch_valuation_us(self, code):
        return self._fetch_valuation(code, "U")


register(_WmshareProvider())
