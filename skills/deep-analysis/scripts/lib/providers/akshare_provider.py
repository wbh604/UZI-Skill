"""AkShare provider · 现有默认主源的正式封装."""
from __future__ import annotations

from datetime import date

from . import register, ProviderError
from .kline_contract import request_parameters, validate_rows
from ..market_router import parse_ticker

try:
    import akshare as ak
    _AK_OK = True
except ImportError:
    ak = None
    _AK_OK = False


class _AkshareProvider:
    name = "akshare"
    requires_key = False
    markets = ("A", "H", "U")

    def is_available(self) -> bool:
        return _AK_OK

    # === 不同维度的统一接口 ===
    # fetch_basic / fetch_financials 等 wave1-2 fetcher 可直接调

    def fetch_financials_a(self, code: str) -> dict:
        if not _AK_OK:
            raise ProviderError("akshare 未安装")
        try:
            df = ak.stock_financial_abstract(symbol=code)
            return {"ok": True, "raw": df.to_dict("records") if df is not None else []}
        except Exception as e:
            raise ProviderError(f"akshare.stock_financial_abstract: {e}")

    @staticmethod
    def _source(*names):
        return next((getattr(ak, name) for name in names if callable(getattr(ak, name, None))), None)

    @staticmethod
    def _rows(df, begin, end, *, shares_to_lots=False, filter_dates=False):
        if df is None:
            raise ProviderError("akshare empty response")
        rows = df.to_dict("records")
        if filter_dates:
            # These endpoints return all history; filter by requested date, not by row count.
            selected = []
            for row in rows:
                raw = row.get("日期", row.get("date", row.get("Date")))
                try:
                    day = date.fromisoformat(str(raw)[:10])
                except (ValueError, TypeError):
                    raise ProviderError("invalid K-line date") from None
                if begin <= day <= end:
                    selected.append(row)
            rows = selected
        if shares_to_lots:
            for row in rows:
                try:
                    row["成交量"] = float(row.get("volume", row.get("成交量"))) / 100
                except (TypeError, ValueError):
                    row["成交量"] = None
        return validate_rows(rows, begin, end)

    def _fetch(self, code, market, period, start, adjust):
        if not _AK_OK:
            raise ProviderError("akshare 未安装")
        period, begin, end, adjust = request_parameters(period, start, adjust, market)
        common = dict(period=period, start_date=begin.strftime("%Y%m%d"),
                      end_date=end.strftime("%Y%m%d"), adjust=adjust)
        errors = []
        if market == "A":
            ti = parse_ticker(str(code))
            if ti.market != "A" or not ti.code.isdigit() or len(ti.code) != 6:
                raise ProviderError("invalid A-share code")
            # Use exact exchange for Sina; do not map an explicitly supplied index to a stock.
            if ti.exchange != parse_ticker(ti.code).exchange:
                raise ProviderError("A-share code/exchange mismatch or unsupported index")
            if ti.code.startswith(("50", "51", "52", "56", "58", "159")):
                primary = self._source("fund_etf_hist_em")
            else:
                primary = self._source("stock_zh_a_hist_em", "stock_zh_a_hist")
            code = ti.code
            if primary:
                try:
                    return self._rows(primary(symbol=code, **common), begin, end)
                except Exception as exc:
                    errors.append(type(exc).__name__)
            secondary = self._source("stock_zh_a_hist_sina")
            if secondary and ti.exchange in ("SH", "SZ"):
                try:
                    df = secondary(symbol=ti.exchange.lower() + code, **common)
                    return self._rows(df, begin, end, shares_to_lots=True)
                except Exception as exc:
                    errors.append(type(exc).__name__)
            daily = self._source("stock_zh_a_daily")
            if daily and period == "daily" and ti.exchange in ("SH", "SZ"):
                try:
                    kw = {k: v for k, v in common.items() if k != "period"}
                    return self._rows(daily(symbol=ti.exchange.lower() + code, **kw),
                                      begin, end, shares_to_lots=True)
                except Exception as exc:
                    errors.append(type(exc).__name__)
        elif market == "H":
            code = str(code).upper().removesuffix(".HK").zfill(5)
            primary = self._source("stock_hk_hist_em", "stock_hk_hist")
            if primary:
                try:
                    return self._rows(primary(symbol=code, **common), begin, end)
                except Exception as exc:
                    errors.append(type(exc).__name__)
            secondary = self._source("stock_hk_hist_sina")
            if secondary:
                try:
                    return self._rows(secondary(symbol=code, period=period, adjust=adjust),
                                      begin, end, filter_dates=True)
                except Exception as exc:
                    errors.append(type(exc).__name__)
        else:
            # US Eastmoney requires an exchange-qualified secid; resolve exactly, never guess.
            code = str(code).upper().removesuffix(".US")
            primary = self._source("stock_us_hist_em", "stock_us_hist")
            spot = self._source("stock_us_spot_em")
            if primary and spot:
                try:
                    matches = {str(v) for v in spot()["代码"] if str(v).partition(".")[2].upper() == code}
                    if len(matches) != 1:
                        raise ProviderError("US ticker not uniquely resolved")
                    return self._rows(primary(symbol=matches.pop(), **common), begin, end)
                except Exception as exc:
                    errors.append(type(exc).__name__)
            secondary = self._source("stock_us_hist_sina")
            if secondary and adjust in ("", "qfq"):
                try:
                    return self._rows(secondary(symbol=code, period=period, adjust=adjust),
                                      begin, end, filter_dates=True)
                except Exception as exc:
                    errors.append(type(exc).__name__)
        raise ProviderError("akshare: no valid bars under requested period/adjustment"
                            + (": " + ", ".join(errors) if errors else ""))

    def fetch_kline_a(self, code: str, period: str = "daily", start: str = "20200101", adjust: str = "qfq"):
        return self._fetch(code, "A", period, start, adjust)

    def fetch_kline_hk(self, code: str, period: str = "daily", start: str = "20200101", adjust: str = "qfq"):
        return self._fetch(code, "H", period, start, adjust)

    def fetch_kline_us(self, code: str, period: str = "daily", start: str = "20200101", adjust: str = "qfq"):
        return self._fetch(code, "U", period, start, adjust)


register(_AkshareProvider())
