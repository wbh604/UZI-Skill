"""Offline collector, report and feature regressions for #132."""
import io
import json
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest

import fetch_capital_flow as capital
from lib import holder_counts as holders
from lib.report.dim_viz import _viz_capital_flow
from lib.stock_features import extract_features

CODE = "600519"
PERIODS = ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
NOTICES = ["2026-03-25", "2026-04-25", "2026-08-25", "2026-10-25"]
AS_OF = date(2026, 12, 21)


def row(period, notice, count, code=CODE):
    return dict(SECURITY_CODE=code, END_DATE=period, HOLD_NOTICE_DATE=notice,
                HOLDER_NUM=count)


def series(counts):
    return [row(*r) for r in zip(PERIODS, NOTICES, counts)]


def test_collector_exact_ticker_query_and_point_in_time(monkeypatch):
    rows = series([130, 120, 110, 100]) + [
        row("2026-09-30", "2026-11-01", 901, "301611"),
        row("2026-09-30", "2026-12-22", 202),
        row("2026-09-30", "2026-11-01", "105"),
        row("2026-11-18", "2026-11-19", 333),
    ]
    calls = []

    def urlopen(request, timeout):
        calls.append(parse_qs(urlsplit(request.full_url).query))
        assert timeout == 8
        return io.BytesIO(json.dumps({"result": {"data": rows[::-1]}}).encode())

    monkeypatch.setattr(holders, "urlopen", urlopen)
    actual = holders.fetch(CODE, AS_OF)
    assert len(calls) == 1 and calls[0]["filter"] == ['(SECURITY_CODE="600519")']
    assert [r["代码"] for r in actual] == [CODE] * 5
    assert [r["股东户数-本次"] for r in actual] == [333, 105, 110, 120, 130]
    assert actual[1]["公告日期"] == "2026-11-01"
    assert holders.summarize(actual) == ("3 季连降", True)


@pytest.mark.parametrize("counts,expected", [
    ([100, 90, 130, 120], False),
    ([130, 125, 115, 100], True),
    ([100, 110, 120, 130], False),
    ([130, 130, 115, 100], False),
    ([130, 0, 115, 100], None),
    ([130, 125, 115, None], None),
])
def test_strict_streak(counts, expected):
    assert holders.summarize(holders.normalize(series(counts), CODE, AS_OF))[1] is expected


def test_gap_and_conflicting_latest_revision_are_unknown():
    rows = series([130, 125, 115, 100])
    assert holders.summarize(holders.normalize(rows[:2] + rows[3:], CODE, AS_OF))[1] is None
    assert holders.summarize(holders.normalize(rows + [
        row("2026-09-30", "2026-10-25", 200),
    ], CODE, AS_OF))[1] is None


def test_capital_flow_entry_point_and_report(monkeypatch):
    rows = series([130, 125, 115, 100]) + [row("2026-08-31", "2026-09-01", 80)]
    monkeypatch.setattr(holders, "fetch", lambda code, _: holders.normalize(rows, code, AS_OF))
    monkeypatch.setattr(capital.ds, "fetch_northbound", lambda _: {})
    monkeypatch.setattr(capital, "_fetch_main_flow", lambda _: {"main_fund_flow_20d": []})
    for name in ("_universe_margin_detail", "_universe_dzjy", "_universe_release_summary",
                 "_universe_release_detail"):
        monkeypatch.setattr(capital, name, lambda *args: [])
    monkeypatch.setattr(capital.ak, "stock_report_fund_hold_detail", lambda **_: None)

    def broad_fetch(**_):
        pytest.fail("Should never query the market-wide holder endpoint")

    monkeypatch.setattr(capital.ak, "stock_zh_a_gdhs", broad_fetch)
    result = capital.main("600519.SH")["data"]
    assert len(result["holder_count_history"]) == 4
    assert len(result["holder_count_off_quarter"]) == 1
    assert "3 季连降" in _viz_capital_flow(result)
    assert "3 季连降" not in _viz_capital_flow({"holders_trend": "3 季连降"})


@pytest.mark.parametrize("flag,expected", [(True, True), (False, False), (None, None), ("True", None)])
def test_evidence_uses_typed_streak_not_label(flag, expected):
    d = {"holders_trend": "3 季连降"}
    if flag is not None:
        d["holders_three_quarter_decline"] = flag
    raw = {"dimensions": {"12_capital_flow": {"data": d}}}
    assert extract_features(raw, {})["holders_concentrating"] is expected
