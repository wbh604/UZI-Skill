"""Offline tests for the opt-in wmshare financials / valuation entry points."""
from types import SimpleNamespace

import pandas as pd
import pytest

import fetch_financials
import fetch_valuation
from lib import providers as pv
from lib.market_router import parse_ticker
from lib.providers import ProviderError, wmshare_provider as wm
from lib.providers.research_contract import (
    validate_financials_contract,
    validate_valuation_contract,
)


def indicator_rows():
    return [
        {"cn": "营业总收入", "k": "totalOperatingIncome",
         "vals": {"2023": 100e8, "2024": 120e8, "2025": 150e8}},
        {"cn": "归母净利润", "k": "netProfitAttributabletoParentCompanyShareholders",
         "vals": {"2023": 10e8, "2024": 12e8, "2025": 18e8}},
        {"cn": "ROE", "k": "roe", "vals": {"2023": 0.10, "2024": 0.12, "2025": 0.15}},
        {"cn": "毛利率", "k": "grossProfitRatio", "vals": {"2023": 0.40, "2024": 0.42, "2025": 0.45}},
        {"cn": "净利率", "k": "netProfitRatio", "vals": {"2023": 0.10, "2024": 0.10, "2025": 0.12}},
        {"cn": "资产负债率", "k": "debtAssetRatio", "vals": {"2023": 0.40, "2024": 0.38, "2025": 0.35}},
        {"cn": "流动比率", "k": "currentRatio", "vals": {"2023": 1.5, "2024": 1.6, "2025": 1.7}},
        {"cn": "总资产周转率", "k": "totalAssetTr", "vals": {"2023": 0.005, "2024": 0.0055, "2025": 0.006}},
        {"cn": "基本每股收益", "k": "basicEps", "vals": {"2023": 1.0, "2024": 1.2, "2025": 1.5}},
        {"cn": "每股净资产", "k": "bps", "vals": {"2023": 5.0, "2024": 5.5, "2025": 6.0}},
        {"cn": "ROIC", "k": "roic", "vals": {"2023": 12.0, "2024": 13.0, "2025": 14.0}},
        {"cn": "经营净现金流", "k": "netCashFlowfromOperatingActivities",
         "vals": {"2023": 11e8, "2024": 13e8, "2025": 15e8}},
        {"cn": "币种", "k": "currency", "vals": {"2025": "CNY"}},
    ]


class FakeStatements:
    def __init__(self, frame=None, fail=False):
        self.frame = frame if frame is not None else pd.DataFrame(indicator_rows())
        self.fail = fail
        self.calls = []

    def indicators(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("mock quota exhaustion")
        return self.frame


class FakeIndicator:
    def __init__(self, mapping=None, fail=False):
        self.mapping = mapping or {}
        self.fail = fail
        self.calls = []

    def get(self, symbol, code):
        self.calls.append((symbol, code))
        if self.fail:
            raise RuntimeError("mock valuation failure")
        return self.mapping.get(code)


class FakeValuation:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def hist_stats(self, symbol, metric, window):
        self.calls.append((symbol, metric, window))
        if self.fail:
            raise RuntimeError("hist failure")
        series = pd.DataFrame([
            {"date": f"2026-{i:02d}-01", "value": float(i)}
            for i in range(1, 121)
        ])
        return {"ok": True, "data": {"series": series}}


def provider_with_statements(frame=None, fail=False):
    p = wm._WmshareProvider()
    stmts = FakeStatements(frame, fail)
    p._client = SimpleNamespace(statements=stmts)
    return p, stmts


def provider_with_valuation(mapping=None, hist_fail=False, indicator_fail=False):
    p = wm._WmshareProvider()
    indicator = FakeIndicator(mapping, indicator_fail)
    valuation = FakeValuation(hist_fail)
    p._client = SimpleNamespace(indicator=indicator, valuation=valuation)
    return p, indicator, valuation


# ── provider mapping / contract tests ─────────────────────────────────────

@pytest.mark.parametrize("method,code,symbol", [
    ("fetch_financials_a", "600519.SH", "600519.SH"),
    ("fetch_financials_hk", "0700.HK", "00700.HK"),
    ("fetch_financials_us", "aapl", "us.AAPL"),
])
def test_wmshare_financials_mapping(method, code, symbol):
    provider, stmts = provider_with_statements()
    out = getattr(provider, method)(code)
    assert stmts.calls[0] == {"symbol": symbol, "years": 6, "period": "annual"}
    assert out["financial_years"] == ["2023", "2024", "2025"]
    assert out["revenue_history"] == [100.0, 120.0, 150.0]
    assert out["net_profit_history"] == [10.0, 12.0, 18.0]
    assert out["roe_history"] == [10.0, 12.0, 15.0]
    assert out["gross_margin_history"] == [40.0, 42.0, 45.0]
    assert out["net_margin_history"] == [10.0, 10.0, 12.0]
    assert out["roe"] == "15.0%"
    assert out["gross_margin"] == "45.0%"
    assert out["net_margin"] == "12.0%"
    assert out["roic"] == "14.0%"
    assert out["financial_health"] == {
        "debt_ratio": 35.0, "current_ratio": 1.7, "roic": 14.0,
        "net_margin_pct": 12.0, "ocf_to_net_income_ratio": 0.83, "fcf_margin": 83.0,
    }
    assert out["dupont"]["asset_turnover"] == 0.6
    assert out["dupont"]["equity_multiplier"] == 1.54
    assert out["dupont"]["roe_reconstructed_pct"] == 11.08
    assert out["revenue_growth_yoy"] == 25.0
    assert out["net_profit_growth_yoy"] == 50.0
    assert out["ocf_history"] == [11.0, 13.0, 15.0]
    assert out["eps"] == 1.5 and out["bps"] == 6.0 and out["currency"] == "CNY"
    assert out["financial_period"] == "2025-12-31"


def test_wmshare_financials_requires_revenue_and_profit():
    frame = pd.DataFrame([{"cn": "ROE", "k": "roe", "vals": {"2025": 0.1}}])
    provider, _ = provider_with_statements(frame)
    with pytest.raises(ProviderError):
        provider.fetch_financials_a("600519.SH")


def test_wmshare_financials_failure_is_provider_error():
    provider, _ = provider_with_statements(fail=True)
    with pytest.raises(ProviderError):
        provider.fetch_financials_a("600519.SH")


def test_validate_financials_contract_rejects_bad_shapes():
    good = {"revenue_history": [1.0], "net_profit_history": [2.0], "financial_years": ["2025"]}
    assert validate_financials_contract(good) is good
    for bad in [
        {"revenue_history": [], "net_profit_history": [], "financial_years": []},
        {**good, "net_profit_history": [1.0, 2.0]},
        {**good, "financial_years": ["25"]},
        {**good, "revenue_history": [float("nan")]},
        {**good, "financial_health": {"debt_ratio": "x"}},
    ]:
        with pytest.raises(ProviderError):
            validate_financials_contract(bad)


@pytest.mark.parametrize("market_method,code,symbol", [
    ("fetch_valuation_a", "600519.SH", "600519.SH"),
    ("fetch_valuation_hk", "0700.HK", "00700.HK"),
    ("fetch_valuation_us", "aapl", "us.AAPL"),
])
def test_wmshare_valuation_mapping(market_method, code, symbol):
    provider, indicator, valuation = provider_with_valuation({
        "$PE_TTM_LAST": 20.5,
        "$PB_LAST": 3.2,
        "$PCT_PE_TTM_5Y_LAST": 0.47,
        "$PCT_PB_TTM_5Y_LAST": 0.23,
    })
    out = getattr(provider, market_method)(code)
    assert out["pe"] == "20.5" and out["pb"] == "3.2"
    assert out["pe_quantile"] == "5 年 47 分位"
    assert out["pb_quantile"] == "23%"
    assert out["_valuation_source"] == "wmshare:indicator.get"
    assert [c[1] for c in indicator.calls] == [
        "$PE_TTM_LAST", "$PB_LAST", "$PCT_PE_TTM_5Y_LAST", "$PCT_PB_TTM_5Y_LAST",
    ]
    if symbol == "600519.SH":
        assert valuation.calls == [("600519.SH", "pe", "5y")]
        assert 2 <= len(out["pe_history"]) <= 60
    else:
        assert valuation.calls == [] and "pe_history" not in out


def test_wmshare_valuation_empty_or_failed_raises():
    provider, _, _ = provider_with_valuation({})
    with pytest.raises(ProviderError):
        provider.fetch_valuation_a("600519.SH")
    provider, _, _ = provider_with_valuation(indicator_fail=True)
    with pytest.raises(ProviderError):
        provider.fetch_valuation_hk("00700.HK")


def test_validate_valuation_contract():
    good = {"pe": "20", "pb": "3", "pe_quantile": "5 年 47 分位", "pb_quantile": "23%"}
    assert validate_valuation_contract(good) is good
    for bad in [{}, {"pe": float("nan")}, {"pe_quantile": 3}, {"pe_history": [0, 1]}]:
        with pytest.raises(ProviderError):
            validate_valuation_contract(bad)


# ── entry-point tests: financials ────────────────────────────────────────

@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("UZI_PROVIDERS_FINANCIALS", raising=False)
    monkeypatch.delenv("UZI_PROVIDERS_VALUATION", raising=False)


def test_financials_default_does_not_touch_wmshare(monkeypatch):
    provider, stmts = provider_with_statements()
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider})
    legacy = {"legacy": True, "revenue_history": [1.0]}
    monkeypatch.setattr(fetch_financials, "_fetch_a_share", lambda ti: legacy)
    result = fetch_financials.main("600519.SH")
    assert result["data"] is legacy
    assert result["source"].startswith("akshare:")
    assert stmts.calls == []


@pytest.mark.parametrize("ticker,market_method", [
    ("600519.SH", "_fetch_a_share"), ("00700.HK", "_fetch_hk"), ("AAPL", "_fetch_us"),
])
def test_financials_opt_in_uses_wmshare_before_legacy(monkeypatch, ticker, market_method):
    provider, _ = provider_with_statements()
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider})
    monkeypatch.setenv("UZI_PROVIDERS_FINANCIALS", "wmshare")
    monkeypatch.setattr(fetch_financials, market_method,
                        lambda ti: pytest.fail("legacy source must not run when wmshare succeeds"))
    result = fetch_financials.main(ticker)
    assert result["source"] == "wmshare:statements.indicators"
    assert result["data"]["revenue_history"] == [100.0, 120.0, 150.0]
    assert result["error"] is None


def test_financials_wmshare_failure_falls_back_to_legacy(monkeypatch):
    provider, _ = provider_with_statements(fail=True)
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider})
    monkeypatch.setenv("UZI_PROVIDERS_FINANCIALS", "wmshare")
    legacy = {"source": "legacy"}
    monkeypatch.setattr(fetch_financials, "_fetch_a_share", lambda ti: legacy)
    result = fetch_financials.main("600519.SH")
    assert result["data"] is legacy
    assert result["source"].startswith("akshare:")


def test_financials_rejects_legacy_akshare_raw_provider_and_falls_back(monkeypatch):
    class LegacyProvider:
        name = "akshare"
        requires_key = False
        markets = ("A",)

        def is_available(self):
            return True

        def fetch_financials_a(self, code):
            return {"ok": True, "raw": [{"unexpected": 1}]}

    provider, _ = provider_with_statements(fail=True)
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider, "akshare": LegacyProvider()})
    monkeypatch.setenv("UZI_PROVIDERS_FINANCIALS", "wmshare,akshare")
    legacy = {"source": "legacy"}
    monkeypatch.setattr(fetch_financials, "_fetch_a_share", lambda ti: legacy)
    result = fetch_financials.main("600519.SH")
    assert result["data"] is legacy


# ── entry-point tests: valuation ─────────────────────────────────────────

def _stub_valuation_deps(monkeypatch):
    monkeypatch.setattr(fetch_valuation.ds, "fetch_basic",
                        lambda ti: {"price": 10.0, "pe_ttm": 99.0, "pb": 9.0,
                                    "name": "Test", "industry": ""})
    monkeypatch.setattr(fetch_valuation, "_fetch_valuation_via_mx", lambda *a, **k: {})
    monkeypatch.setattr(fetch_valuation, "ak", SimpleNamespace(
        hk_valuation_comparison_em=lambda **k: pd.DataFrame(),
        stock_zh_valuation_baidu=lambda **k: pd.DataFrame(),
        stock_industry_pe_ratio_cninfo=lambda **k: pd.DataFrame(),
    ))
    import fetch_financials as fin
    monkeypatch.setattr(fin, "main", lambda ticker: {"data": {}})


def test_valuation_default_does_not_touch_wmshare(monkeypatch):
    _stub_valuation_deps(monkeypatch)
    provider, indicator, _ = provider_with_valuation({
        "$PE_TTM_LAST": 20.5, "$PB_LAST": 3.2,
        "$PCT_PE_TTM_5Y_LAST": 0.47, "$PCT_PB_TTM_5Y_LAST": 0.23,
    })
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider})
    result = fetch_valuation.main("00700.HK")
    assert result["data"]["pe"] == "99.0"
    assert indicator.calls == []


def test_valuation_opt_in_overrides_with_wmshare(monkeypatch):
    _stub_valuation_deps(monkeypatch)
    provider, _, _ = provider_with_valuation({
        "$PE_TTM_LAST": 20.5, "$PB_LAST": 3.2,
        "$PCT_PE_TTM_5Y_LAST": 0.47, "$PCT_PB_TTM_5Y_LAST": 0.23,
    })
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider})
    monkeypatch.setenv("UZI_PROVIDERS_VALUATION", "wmshare")
    result = fetch_valuation.main("00700.HK")
    data = result["data"]
    assert data["pe"] == "20.5" and data["pb"] == "3.2"
    assert data["pe_quantile"] == "5 年 47 分位"
    assert data["pb_quantile"] == "23%"
    assert data["_valuation_source"] == "wmshare:indicator.get"
    assert "wmshare:indicator.get" in result["source"]


def test_valuation_wmshare_failure_keeps_legacy_values(monkeypatch):
    _stub_valuation_deps(monkeypatch)
    provider, _, _ = provider_with_valuation(indicator_fail=True)
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider})
    monkeypatch.setenv("UZI_PROVIDERS_VALUATION", "wmshare")
    result = fetch_valuation.main("00700.HK")
    assert result["data"]["pe"] == "99.0"
    assert "wmshare" not in result["source"]
