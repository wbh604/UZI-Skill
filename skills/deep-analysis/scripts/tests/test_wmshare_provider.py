"""Offline tests for the optional wmshare provider (no network, no wmshare install required)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class _FakeDF:
    def __init__(self, rows):
        self._rows = rows
        self.empty = not rows
        self.columns = []

    def to_dict(self, orient="records"):
        assert orient == "records"
        return list(self._rows)


class _FakeKline:
    def __init__(self, rows=None, exc=None):
        self.rows = rows or []
        self.exc = exc
        self.calls = []

    def bars(self, **kwargs):
        self.calls.append(kwargs)
        if self.exc:
            raise self.exc
        return _FakeDF(self.rows)


class _FakeClient:
    def __init__(self, kline):
        self.kline = kline


def _provider(kline):
    from lib.providers.wmshare_provider import _WmshareProvider

    p = _WmshareProvider()
    p._client = _FakeClient(kline)
    return p


def test_registered_in_provider_registry():
    from lib.providers import get

    assert get("wmshare") is not None
    assert get("wmshare").name == "wmshare"


def test_is_available_false_when_wmshare_missing(monkeypatch):
    from lib.providers.wmshare_provider import _WmshareProvider

    monkeypatch.setitem(sys.modules, "wmshare", None)
    p = _WmshareProvider()
    assert p.is_available() is False
    with pytest.raises(Exception):
        p._get_client()


def test_fetch_kline_a_maps_columns_units_and_args(monkeypatch):
    from lib.providers.wmshare_provider import _WmshareProvider

    kline = _FakeKline(rows=[
        {"date": "2026-12-24", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2,
         "volume": 123400.0, "amount": 1258680.0, "percent": 0.02},
        {"date": "2026-12-25", "open": 10.2, "high": 10.4, "low": 10.0, "close": 10.1,
         "volume": 200000.0, "amount": 2020000.0, "percent": -0.0098},
    ])
    p = _provider(kline)
    # Avoid depending on the real clock for n/begin/end values.
    import lib.providers.wmshare_provider as mod

    class _FixedDate(mod.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 29)

    monkeypatch.setattr(mod, "date", _FixedDate)

    rows = p.fetch_kline_a("600519.SH", period="daily", start="20261201", adjust="qfq")
    assert len(rows) == 2
    assert rows[0]["日期"] == "2026-12-24"
    assert rows[0]["开盘"] == 10.0 and rows[0]["收盘"] == 10.2
    assert rows[0]["最高"] == 10.5 and rows[0]["最低"] == 9.8
    # volume: wmshare shares -> UZI A-share lots (手)
    assert rows[0]["成交量"] == pytest.approx(1234.0)
    # amount stays in yuan
    assert rows[0]["成交额"] == pytest.approx(1258680.0)
    # percent: decimal -> percent points
    assert rows[0]["涨跌幅"] == pytest.approx(2.0)
    assert rows[1]["涨跌幅"] == pytest.approx(-0.98)

    call = kline.calls[0]
    assert call["symbol"] == "600519"
    assert call["adj"] == "qfq"
    assert call["begin"] == "2026-12-01"
    assert call["end"] == "2026-12-29"
    assert 120 <= call["n"] <= 1000
    assert "freq" not in call


def test_fetch_kline_unadjusted_and_weekly():
    kline = _FakeKline(rows=[{
        "date": "2026-12-25", "open": 1, "high": 2, "low": 0.5, "close": 1.5,
        "volume": 100.0, "amount": 150.0, "percent": 0.01,
    }])
    p = _provider(kline)
    p.fetch_kline_a("600519", period="weekly", start="", adjust="")
    call = kline.calls[-1]
    assert call["adj"] is None
    assert call.get("freq") == "W"
    assert call["n"] == 120  # no start -> default recent window


def test_fetch_kline_hk_us_symbols_and_no_lot_conversion():
    kline = _FakeKline(rows=[{
        "date": "2026-12-25", "open": 1, "high": 2, "low": 0.5, "close": 1.5,
        "volume": 100.0, "amount": 150.0, "percent": 0.01,
    }])
    p = _provider(kline)
    p.fetch_kline_hk("0700.HK", start="")
    assert kline.calls[-1]["symbol"] == "00700"
    assert p.fetch_kline_hk("0700.HK", start="")[0]["成交量"] == pytest.approx(100.0)
    # separate call for US
    p.fetch_kline_us("aapl.us", start="")
    assert kline.calls[-1]["symbol"] == "AAPL"
    assert p.fetch_kline_us("aapl.us", start="")[0]["成交量"] == pytest.approx(100.0)


def test_empty_or_error_raises_provider_error():
    from lib.providers import ProviderError

    p = _provider(_FakeKline(rows=[]))
    with pytest.raises(ProviderError):
        p.fetch_kline_a("600519", start="")

    p2 = _provider(_FakeKline(exc=RuntimeError("boom")))
    with pytest.raises(ProviderError):
        p2.fetch_kline_a("600519", start="")
