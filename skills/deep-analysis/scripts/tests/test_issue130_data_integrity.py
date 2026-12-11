"""Regression tests for #130 using synthetic, offline provider data."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

import fetch_financials
import fetch_industry
import fetch_futures
import fetch_materials
import fetch_sentiment
import fetch_trap_signals
from lib import data_sources as ds, hk_data_sources as hk, hottrend
from lib.fin_models import compute_dcf
from lib.industry_mapping import resolve_csrc_industry
from lib.market_router import parse_ticker
from lib.pipeline.score_fns import score_dimensions
from lib.report.dim_viz import _viz_trap
from lib.self_review import check_industry_mapping_sanity
from lib.stock_features import extract_features
from lib.stock_style import apply_style_weights

CODE = "600519.SH"
HK = "00700.HK"
NAME = "示例公司"


def balance(report, notice, cash, short):
    return {"REPORT_DATE": report, "NOTICE_DATE": notice, "MONETARYFUNDS": cash * 1e8,
            "TOTAL_LIABILITIES": 80e8, "TOTAL_PARENT_EQUITY": 20e8,
            "SHORT_LOAN": short * 1e8, "LONG_LOAN": 0, "BOND_PAYABLE": 0,
            "NONCURRENT_LIAB_1YEAR": 0, "LEASE_LIAB": 0}


@pytest.mark.parametrize("reverse", [False, True])
def test_balance_sheet_latest_published_eligible_row_and_debt_units(reverse):
    rows = [balance("2026-09-30", "2026-10-25", 10, 30),
            balance("2026-06-30", "2026-08-26", 1, 3),
            balance("2026-11-30", "2026-12-02", 999, 99),
            balance("2026-12-31", "2026-11-15", 999, 99),
            balance("bad", "2026-10-25", 999, 99)]
    out = fetch_financials._a_share_balance_sheet(pd.DataFrame(rows[::-1] if reverse else rows), date(2026, 11, 30))
    assert (out["cash"], out["equity"], out["total_liabilities"], out["total_debt"]) == (10, 20, 80, 30)
    assert out["balance_sheet_date"] == "2026-09-30" and out["balance_sheet_notice_date"] == "2026-10-25"


def test_unknown_debt_does_not_leak_old_cache_into_dcf_and_explicit_zeros_valid():
    row = balance("2026-09-30", "2026-10-25", 10, 0)
    known = fetch_financials._a_share_balance_sheet(pd.DataFrame([row]), date(2026, 11, 30))
    assert known["total_debt"] == 0
    partial = fetch_financials._a_share_balance_sheet(pd.DataFrame([{**row, "LONG_LOAN": None}]), date(2026, 11, 30))
    assert "total_debt" not in partial and partial["debt_missing_components"] == ["long_borrowings"]
    assert fetch_financials._a_share_balance_sheet(
        pd.DataFrame([row]).drop(columns=["NOTICE_DATE"]), date(2026, 11, 30)) == {}
    for health, expected in [(known, 0), (partial, None), ({"total_debt": 80, "cash": 10}, None)]:
        raw = {"ticker": CODE, "market": "A", "dimensions": {"1_financials": {"data": {"financial_health": health}}}}
        features = extract_features(raw, {})
        assert features["total_debt_yi"] == expected
        dcf = compute_dcf({**features, "fcf_latest_yi": 10, "shares_outstanding_yi": 2})
        if expected is None:
            assert dcf["intrinsic_per_share"] is None and dcf["status"] == "net_debt_unverified"
        else:
            assert dcf["net_debt_yi"] == -10 and dcf["intrinsic_per_share"] > 0


def test_industry_missing_does_not_call_sources_or_accept_concrete_matching(monkeypatch):
    table = pd.DataFrame({"行业名称": ["废弃资源综合利用业", "畜牧业"]})
    monkeypatch.setattr(fetch_industry, "_cninfo_industry_metrics", Mock(side_effect=AssertionError("unknown industry")))
    for unknown in (None, "", " 综合 "):
        assert resolve_csrc_industry(unknown, table) is None
        assert fetch_industry.main(unknown)["data"]["industry"] is None
    data = {"0_basic": {"data": {"industry": None}},
            "7_industry": {"data": {"cninfo_metrics": {"industry_name_match": "废弃资源综合利用业"}}}}
    assert check_industry_mapping_sanity({"dims": data})[0].severity == "critical"
    monkeypatch.setattr(ds, "fetch_basic", lambda _: {"industry": None})
    assert fetch_materials.main("00700.HK")["data"]["materials_detail"] == []
    assert fetch_futures.main("综合")["data"]["linked_contract"] is None



@pytest.mark.parametrize("primary", [True, False])
def test_renamed_hk_provider_passes_period_adjust_and_normalizes(primary, monkeypatch):
    native_em = pd.DataFrame([{"日期": "2026-12-04", "开盘": 10, "最高": 12, "最低": 9, "收盘": 11}])
    native_sina = pd.DataFrame([{"date": date(2026, 11, 20), "open": 1, "high": 2, "low": 1, "close": 2},
                                {"date": date(2026, 12, 4), "open": 10, "high": 12, "low": 9, "close": 11}])
    em = Mock(return_value=native_em if primary else pd.DataFrame())
    sina = Mock(return_value=native_sina)
    monkeypatch.setattr(ds, "ak", SimpleNamespace(stock_hk_hist_em=em, stock_hk_hist_sina=sina))
    monkeypatch.setattr(ds, "_retry", lambda fn, **_: fn())
    assert [r["收盘"] for r in ds._kline_hk_chain(parse_ticker(HK), "weekly", "20261201", "hfq")] == [11]
    em.assert_called_once_with(symbol="00700", period="weekly", start_date="20261201", adjust="hfq")
    if not primary:
        sina.assert_called_once_with(symbol="00700", period="weekly", adjust="hfq")


def test_hk_fallback_names_and_no_numeric_sentiment(monkeypatch):
    monkeypatch.setattr(hk, "ak", SimpleNamespace(
        stock_individual_basic_info_hk_xq=Mock(side_effect=RuntimeError("offline")),
        stock_hk_company_profile_em=Mock(return_value=pd.DataFrame([{"公司名称": NAME}])),
        stock_hk_security_profile_em=Mock(return_value=pd.DataFrame()),
    ))
    assert hk.fetch_hk_basic("00700")["name"] == NAME
    monkeypatch.setattr(hk, "fetch_hk_basic_combined", lambda *_: {})
    monkeypatch.setattr(ds, "ak", SimpleNamespace(stock_hk_spot_em=Mock(side_effect=RuntimeError("offline"))))
    monkeypatch.setattr(ds, "_retry", lambda fn, **_: fn())
    monkeypatch.setattr(ds, "_mx_available", lambda: False)
    monkeypatch.setattr(ds, "_fetch_price_tencent_qt", lambda *_: {"name": NAME, "price": 10})
    assert ds._fetch_basic_hk(parse_ticker(HK))["name"] == NAME
    monkeypatch.setattr(hottrend, "get_hot_trend", Mock(side_effect=AssertionError("numeric code not a name")))
    assert hottrend.get_hot_mentions("99999")["keywords_used"] == []
    monkeypatch.setattr(ds, "fetch_basic", lambda _: {"name": "00700.HK"})
    monkeypatch.setattr(fetch_sentiment, "search", Mock(side_effect=AssertionError("numeric code not a name")))
    assert fetch_sentiment.main(HK)["data"]["sentiment_data_available"] is False


@pytest.mark.parametrize("results", [[], [{"error": "offline"}], [{"body": "另一个公司稳赚 强烈推荐"}]])
def test_no_usable_risk_samples_never_award_safe_score(monkeypatch, results):
    monkeypatch.setattr(fetch_trap_signals, "search", lambda *args, **kwargs: results)
    entry = fetch_trap_signals.main(NAME)
    assert entry["data"]["trap_score"] is None and entry["fallback"]
    raw = {"ticker": CODE, "market": "A", "dimensions": {"18_trap": entry}}
    scored = score_dimensions(raw)
    assert scored["dimensions"]["18_trap"]["weight"] == 0
    assert "证据不足" in _viz_trap(entry["data"])
    assert extract_features(raw, scored)["is_safe"] is None
    assert apply_style_weights([], scored, "balanced")["fundamental_score"] == scored["fundamental_score"]


def test_scan_distinguishes_clean_samples_and_actual_high_risk(monkeypatch):
    monkeypatch.setattr(fetch_trap_signals, "search", lambda *a, **k: [{"body": f"{NAME}公布季报"}])
    clean = fetch_trap_signals.main(NAME)["data"]
    assert clean["trap_score"] == 9 and clean["signals_with_samples"] == 8
    high = {"trap_level": "high-risk", "trap_score": 1, "signals_hit_count": 8}
    for payload, expected in [(clean, 9), (high, 1), ({"trap_score": 9, "trap_level": "安全"}, None)]:
        raw = {"ticker": CODE, "dimensions": {"18_trap": {"data": payload}}}
        assert score_dimensions(raw)["dimensions"]["18_trap"]["score"] == expected
