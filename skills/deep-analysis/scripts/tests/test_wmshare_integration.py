"""Offline tests exercising the actual K-line entry point, no SDK/API calls."""
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

import fetch_kline
from lib import cache, data_sources as ds, providers as pv
from lib.kline_quality import resume_matches_kline_provider
from lib.market_router import parse_ticker
from lib.providers import kline_contract as contract, wmshare_provider as wm
from lib.providers.akshare_provider import _AkshareProvider
from lib.providers import akshare_provider as akp
from lib.providers import baostock_provider as bsp
from lib.providers import tushare_provider as tsp


def sdk_row(day="2026-12-24", close=11):
    return dict(date=day, open=10, high=15, low=9, close=close,
                volume=123400, amount=1258680, percent=.02)


def native_row(day="2026-12-24", close=12):
    return {"日期": day, "开盘": 10, "收盘": close, "最高": 15,
            "最低": 9, "成交量": 1234.0}


class FakeBars:
    def __init__(self, rows=None, fail=False):
        self.calls = []
        self.rows = rows if rows is not None else [sdk_row()]
        self.fail = fail

    def bars(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("mock quota exhaustion")
        return pd.DataFrame(self.rows)


class Fallback:
    markets = ("A", "H", "U")
    requires_key = False

    def __init__(self, name="akshare", rows=None, available=True):
        self.name = name
        self.rows = rows if rows is not None else [native_row()]
        self.available = available
        self.calls = []

    def is_available(self):
        return self.available

    def fetch_kline_a(self, **kwargs):
        self.calls.append(kwargs)
        return self.rows

    fetch_kline_hk = fetch_kline_us = fetch_kline_a


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "CACHE_ROOT", tmp_path)
    monkeypatch.setattr(cache, "NO_CACHE", False)
    monkeypatch.setattr(contract, "market_today", lambda _: date(2026, 12, 31))
    monkeypatch.delenv("UZI_PROVIDERS_KLINE", raising=False)


def install_fake(monkeypatch, bars=None, fallback=None):
    bars = bars if bars is not None else FakeBars()
    provider = wm._WmshareProvider()
    provider._client = SimpleNamespace(kline=bars)
    fallback = fallback if fallback is not None else Fallback()
    monkeypatch.setattr(pv, "_REGISTRY", {"wmshare": provider, "akshare": fallback})
    return bars, provider, fallback


@pytest.mark.parametrize("ticker,symbol,volume", [
    ("600519.SH", "600519.SH", 1234), ("00700.HK", "00700.HK", 123400),
    ("AAPL", "us.AAPL", 123400),
])
def test_real_entrypoint_prefers_wmshare(monkeypatch, ticker, symbol, volume):
    bars, _, fallback = install_fake(monkeypatch)
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare,akshare")
    rows = ds.fetch_kline(parse_ticker(ticker), start="20261201", adjust="hfq", period="weekly")
    assert rows[0]["_kline_source"] == "wmshare"
    assert rows[0]["成交量"] == volume and rows[0]["涨跌幅"] == 2
    assert rows[0]["成交额"] == 1258680
    assert bars.calls == [dict(symbol=symbol, adj="hfq", freq="W",
                              begin="2026-12-01", end="2026-12-31", n=5)]
    assert not fallback.calls


@pytest.mark.parametrize("ticker,legacy", [
    ("600519.SH", "_kline_a_share_chain"),
    ("00700.HK", "_kline_hk_chain"),
    ("AAPL", "_kline_us_chain"),
])
def test_default_does_not_call_opt_in_even_when_installed(monkeypatch, ticker, legacy):
    bars, _, fallback = install_fake(monkeypatch)
    monkeypatch.setattr(ds, legacy, lambda *args: [native_row()])
    assert ds.fetch_kline(parse_ticker(ticker), start="20261201")[0]["收盘"] == 12
    assert not bars.calls and not fallback.calls


@pytest.mark.parametrize("bad_rows,fail", [
    ([], False), ([{**sdk_row(), "high": 5}], False),
    ([sdk_row(), sdk_row()], False),
    ([sdk_row("2026-11-01")], False),
    ([sdk_row("not a date")], False),
    ([sdk_row(), {**sdk_row("2026-12-25"), "close": float("nan")}], False),
    ([], True),
])
def test_invalid_or_failed_wmshare_falls_back_with_same_contract(monkeypatch, bad_rows, fail):
    bars, _, fallback = install_fake(monkeypatch, FakeBars(bad_rows, fail=fail))
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare")
    rows = ds.fetch_kline(parse_ticker("00700.HK"), period="weekly", start="20261201", adjust="")
    assert rows[0]["_kline_source"] == "akshare" and rows[0]["收盘"] == 12
    assert fallback.calls == [dict(code="00700.HK", period="weekly", start="20261201", adjust="")]
    assert len(bars.calls) == 1


def test_missing_dependency_never_imported_and_fallback(monkeypatch):
    bars, provider, fallback = install_fake(monkeypatch)
    provider._client = None
    monkeypatch.setattr(wm.importlib.util, "find_spec", lambda _: None)
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare,akshare")
    assert ds.fetch_kline(parse_ticker("AAPL"), start="20261201")[0]["_kline_source"] == "akshare"
    assert not bars.calls and len(fallback.calls) == 1


def test_too_long_window_skips_sdk_without_spending_quota(monkeypatch):
    bars, _, fallback = install_fake(monkeypatch)
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare")
    assert ds.fetch_kline(parse_ticker("600519.SH"), start="20220101")[0]["_kline_source"] == "akshare"
    assert not bars.calls and len(fallback.calls) == 1


@pytest.mark.parametrize("period,start,adjust", [
    ("5min", "20261201", "qfq"), ("daily", "20260230", "qfq"),
    ("daily", "20270101", "qfq"), ("daily", "20261201", "unsupported"),
])
def test_invalid_request_never_calls_any_source(monkeypatch, period, start, adjust):
    bars, _, fallback = install_fake(monkeypatch)
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare")
    result = ds.fetch_kline(parse_ticker("AAPL"), period=period, start=start, adjust=adjust)
    assert "_kline_fetch_error" in result[0]
    assert not bars.calls and not fallback.calls


def test_all_failed_does_not_use_unsafe_legacy_paths(monkeypatch):
    bars, _, _ = install_fake(monkeypatch, FakeBars([], fail=True), Fallback(rows=[]))
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare")
    monkeypatch.setattr(ds, "_kline_us_chain", lambda *args: pytest.fail("unsafe legacy path"))
    assert "_kline_fetch_error" in ds.fetch_kline(parse_ticker("AAPL"), start="20261201")[0]


def test_cache_separates_default_explicit_order_and_restored_default(monkeypatch):
    bars, _, fallback = install_fake(monkeypatch)
    monkeypatch.setattr(ds, "_kline_a_share_chain", lambda *args: [native_row(close=13)])
    ti = parse_ticker("600519.SH")
    check = lambda: ds.fetch_kline(ti, start="20261201")[0]["收盘"]
    assert check() == 13
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare, akshare")
    assert check() == check() == 11 and len(bars.calls) == 1
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "akshare,wmshare")
    assert check() == 12 and len(fallback.calls) == 1
    monkeypatch.delenv("UZI_PROVIDERS_KLINE")
    assert check() == 13 and len(bars.calls) == 1


def test_report_source_and_resume_guard(monkeypatch):
    bars = FakeBars([sdk_row("2026-12-23"), sdk_row("2026-12-24")])
    install_fake(monkeypatch, bars)
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare,akshare")
    monkeypatch.setattr(fetch_kline, "fetch_chip_distribution", lambda _: {})
    result = fetch_kline.main("600519.SH")
    assert result["source"] == "kline:wmshare"
    data = result["data"]
    assert data["kline_count"] == 2 and resume_matches_kline_provider(data)
    assert not resume_matches_kline_provider({"kline_count": 2})
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "akshare,wmshare")
    assert not resume_matches_kline_provider(data)
    monkeypatch.delenv("UZI_PROVIDERS_KLINE")
    assert not resume_matches_kline_provider(data)
    assert resume_matches_kline_provider({"kline_count": 2})


@pytest.mark.parametrize("endpoint", ["stock_zh_a_hist", "stock_zh_a_hist_em"])
def test_akshare_old_and_renamed_primary_preserve_adjustment(monkeypatch, endpoint):
    calls = []
    def hist(**kwargs):
        calls.append(kwargs)
        return pd.DataFrame([native_row()])
    monkeypatch.setattr(akp, "_AK_OK", True)
    monkeypatch.setattr(akp, "ak", SimpleNamespace(**{endpoint: hist}))
    rows = _AkshareProvider().fetch_kline_a("600519.SH", period="monthly", start="20261201", adjust="hfq")
    assert rows[0]["收盘"] == 12
    assert calls == [dict(symbol="600519", period="monthly", start_date="20261201",
                          end_date="20261231", adjust="hfq")]


def test_akshare_us_requires_exact_secid(monkeypatch):
    calls = []
    def hist(**kwargs):
        calls.append(kwargs)
        return pd.DataFrame([native_row()])
    monkeypatch.setattr(akp, "_AK_OK", True)
    monkeypatch.setattr(akp, "ak", SimpleNamespace(stock_us_hist_em=hist,
        stock_us_spot_em=lambda: pd.DataFrame({"代码": ["105.AAPL", "105.AAP", "106.MSFT"]})))
    assert _AkshareProvider().fetch_kline_us("AAPL", start="20261201", adjust="hfq")
    assert calls[0]["symbol"] == "105.AAPL" and calls[0]["adjust"] == "hfq"


def test_baostock_preserves_adjustment_and_volume(monkeypatch):
    calls = []
    class Response:
        error_code = "0"
        count = 0
        def next(self):
            self.count += 1
            return self.count == 1
        def get_row_data(self):
            return ["2026-12-24", "10", "15", "9", "12", "123400", "1200000", "2", "3"]
    def history(*args, **kwargs):
        calls.append(kwargs)
        return Response()
    monkeypatch.setattr(bsp, "_BS_OK", True)
    monkeypatch.setattr(bsp, "bs", SimpleNamespace(query_history_k_data_plus=history))
    provider = bsp._BaostockProvider()
    provider._logged_in = True
    rows = provider.fetch_kline_a("600519.SH", start="20261201", adjust="hfq")
    assert rows[0]["成交量"] == 1234 and calls[0]["adjustflag"] == "1"
    with pytest.raises(pv.ProviderError):
        provider.fetch_kline_a("600519", start="20261201", period="weekly")
    assert len(calls) == 1


def test_tushare_does_not_silently_return_unadjusted(monkeypatch):
    p = tsp._TushareProvider()
    pro = SimpleNamespace(daily=lambda **_: pd.DataFrame([
        dict(trade_date="20261224", open=10, high=15, low=9, close=12, vol=100, amount=10)]),
        adj_factor=lambda **_: pd.DataFrame())
    monkeypatch.setattr(p, "_get_pro", lambda: pro)
    with pytest.raises(pv.ProviderError):
        p.fetch_kline_a("600519.SH", start="20261201", adjust="qfq")
    rows = p.fetch_kline_a("600519.SH", start="20261201", adjust="")
    assert rows[0]["成交额"] == 10000
    with pytest.raises(pv.ProviderError):
        p.fetch_kline_a("600519.SH", start="20261201", period="monthly")


def test_explicit_wrong_a_exchange_is_not_remapped(monkeypatch):
    calls, provider, _ = install_fake(monkeypatch)
    with pytest.raises(pv.ProviderError):
        provider.fetch_kline_a("000001.SH", start="20261201")
    with pytest.raises(pv.ProviderError):
        provider.fetch_kline_a("600519.SZ", start="20261201")
    assert not calls.calls


def test_pipeline_recollects_when_provider_config_changes(monkeypatch):
    import importlib
    import time
    from lib.pipeline.process_runner import ProcessOutcome
    from lib.kline_quality import kline_provider_signature
    collect = importlib.import_module("lib.pipeline.collect")
    seen = []
    monkeypatch.setenv("UZI_DEPTH", "lite")
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "wmshare")
    snapshot = {"kline_count": 20, "_kline_provider_config": kline_provider_signature()}
    previous = {"dimensions": {"2_kline": {"data": snapshot, "_pipeline": {
        "quality": "full", "fetched_at": time.time()
    }}}}

    def fake_jobs(jobs, **kwargs):
        seen.extend(job.key for job in jobs)
        return [ProcessOutcome(key=job.key, value=(job.key, {"data": {}}, {})) for job in jobs]
    monkeypatch.setattr(collect, "run_process_jobs", fake_jobs)
    collect.collect("600519.SH", raw_previous=previous)
    assert "2_kline" not in seen
    monkeypatch.setenv("UZI_PROVIDERS_KLINE", "akshare,wmshare")
    seen.clear()
    collect.collect("600519.SH", raw_previous=previous)
    assert "2_kline" in seen
    monkeypatch.delenv("UZI_PROVIDERS_KLINE")
    seen.clear()
    collect.collect("600519.SH", raw_previous=previous)
    assert "2_kline" in seen


def test_all_manifests_and_version_config_are_consistent():
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[4]
    version = json.loads((root / ".claude-plugin/plugin.json").read_text())["version"]
    for name in (".cursor-plugin/plugin.json", "package.json",
                 "gemini-extension.json", ".version-bump.json"):
        assert json.loads((root / name).read_text())["version"] == version
    for p in [root / "SKILL.md", *(root / "skills").glob("*/SKILL.md")]:
        assert f"version: {version}" in p.read_text().split("---", 2)[1]
