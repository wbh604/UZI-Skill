"""Dimension 1 · 财报 — 产出 viz 需要的完整 shape.

Output shape (matches report viz expectations):
{
  "roe": "18.7%", "net_margin": "...", "revenue_growth": "...", "fcf": "...",
  "roe_history":        [12.4, 14.1, 15.8, 16.2, 17.5, 18.7],   # 5Y+
  "revenue_history":    [21.5, 25.8, 28.6, 32.1, 38.4, 49.2],   # 亿
  "net_profit_history": [4.2,  5.1,  5.9,  6.8,  8.3,  10.5],   # 亿
  "financial_years":    ["2020", "2021", "2022", "2023", "2024", "25Q1"],
  "dividend_years":     ["2020", ...],
  "dividend_amounts":   [...],   # 元/10 股
  "dividend_yields":    [...],   # %
  "financial_health": {
      "current_ratio": 2.4,
      "debt_ratio":    28.5,
      "fcf_margin":   118.0,
      "roic":          22.3,
  }
}
"""
from __future__ import annotations

import json
import math
import sys
import traceback
from datetime import date, datetime
from zoneinfo import ZoneInfo

import akshare as ak  # type: ignore
from lib import data_sources as ds
from lib.market_router import parse_ticker


def _to_float(v) -> float:
    try:
        if v in (None, "", "--", "-"):
            return 0.0
        return float(str(v).replace(",", "").replace("%", ""))
    except (ValueError, TypeError):
        return 0.0


def _to_float_or_none(v) -> float | None:
    """Parse a numeric cell while preserving a legitimate zero."""
    try:
        if v is None or str(v).strip() in ("", "--", "-"):
            return None
        parsed = float(str(v).replace(",", "").replace("%", ""))
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        return None


_REVENUE_GROWTH_COLUMNS = (
    "主营业务收入增长率(%)",
    "营业总收入同比增长(%)",
    "营业收入同比增长率(%)",
    "营业收入增长率(%)",
)


def _latest_reported_revenue_growth(df, date_col: str) -> tuple[float | None, str | None, str | None]:
    """Return the newest explicit report-period revenue YoY and its provenance."""
    if df is None or df.empty or date_col not in df.columns:
        return None, None, None
    available = [column for column in _REVENUE_GROWTH_COLUMNS if column in df.columns]
    if not available:
        return None, None, None
    for _, row in df.sort_values(date_col, ascending=False).iterrows():
        for column in available:
            value = _to_float_or_none(row.get(column))
            if value is not None:
                return value, str(row.get(date_col))[:10], column
    return None, None, None


def _mx_search_table(result: dict) -> tuple[dict, dict]:
    """Return the first MX search table and its label map."""
    if not isinstance(result, dict) or result.get("error"):
        return {}, {}
    data = result.get("data") or {}
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    search = (inner or {}).get("searchDataResultDTO") or {}
    dto_list = search.get("dataTableDTOList") or []
    if not dto_list or not isinstance(dto_list[0], dict):
        return {}, {}
    dto = dto_list[0]
    table = dto.get("rawTable") or dto.get("table") or {}
    name_map = dto.get("nameMap") or {}
    if isinstance(name_map, list):
        name_map = {str(i): value for i, value in enumerate(name_map)}
    return (table if isinstance(table, dict) else {}), name_map


def _parse_mx_roe_series(result: dict) -> dict:
    """Extract an oldest-to-newest annual weighted-ROE series."""
    table, name_map = _mx_search_table(result)
    heads = table.get("headName") or []
    series_key = next(
        (
            key
            for key in table
            if key != "headName"
            and (
                "ROE" in str(name_map.get(key) or name_map.get(str(key)) or key).upper()
                or "净资产收益率" in str(name_map.get(key) or name_map.get(str(key)) or key)
            )
        ),
        None,
    )
    if series_key is None:
        series_key = next(
            (
                key
                for key, values in table.items()
                if key != "headName" and isinstance(values, list) and values
            ),
            None,
        )
    if series_key is None:
        return {}

    import re

    by_year: dict[str, float] = {}
    for index, raw in enumerate(table.get(series_key) or []):
        head = str(heads[index]) if index < len(heads) else ""
        if "季" in head or "中报" in head:
            continue
        match = re.search(r"(20\d{2})", head)
        value = _to_float_or_none(raw)
        if match and value is not None:
            by_year[match.group(1)] = round(value, 2)
    if not by_year:
        return {}

    years = sorted(by_year)[-6:]
    history = [by_year[year] for year in years]
    return {
        "roe_history": history,
        "financial_years": years,
        "roe": f"{history[-1]:.1f}%",
    }


def _fetch_roe_history_via_mx(code: str, name_hint: str = "") -> dict:
    """Fetch annual weighted ROE through MX when the primary source fails."""
    try:
        from lib.mx_api import MXClient
        client = MXClient()
    except Exception:
        return {}
    if not client.available:
        return {}

    label = name_hint.strip() or code
    for query in (
        f"{label} 近五年加权净资产收益率",
        f"{code} 近五年加权净资产收益率ROE",
        f"{code} 历年年报净资产收益率ROE(加权)",
    ):
        try:
            parsed = _parse_mx_roe_series(client.query(query))
        except Exception:
            continue
        if parsed.get("roe_history"):
            parsed["_mx_roe_query"] = query
            return parsed
    return {}


def _fetch_financial_health_via_mx(code: str, name_hint: str = "") -> dict:
    """Fetch balance-sheet quality ratios through MX."""
    try:
        from lib.mx_api import MXClient
        client = MXClient()
    except Exception:
        return {}
    if not client.available:
        return {}

    label = name_hint.strip() or code
    try:
        result = client.query(f"{label} 流动比率 资产负债率 总资产净利率 销售净利率")
    except Exception:
        return {}
    table, name_map = _mx_search_table(result)
    heads = [str(head) for head in (table.get("headName") or [])]
    annual_index = next(
        (i for i, head in enumerate(heads) if "年报" in head and "季" not in head and "中报" not in head),
        0,
    )
    health: dict = {}
    for key, values in table.items():
        if key == "headName" or not isinstance(values, list) or not values:
            continue
        label_text = str(name_map.get(key) or name_map.get(str(key)) or key)
        raw = values[annual_index] if annual_index < len(values) else values[0]
        value = _to_float_or_none(raw)
        if value is None:
            continue
        if "流动比率" in label_text:
            health["current_ratio"] = value
        elif "资产负债率" in label_text:
            health["debt_ratio"] = value
        elif "总资产净利率" in label_text or "ROA" in label_text.upper():
            health["roic"] = value
        elif "销售净利率" in label_text or ("净利率" in label_text and "总资产" not in label_text):
            health["net_margin_pct"] = value
    return health


def _to_yi(v) -> float:
    """Convert raw (often 元) to 亿."""
    n = _to_float(v)
    return round(n / 1e8, 2)


def _drop_all_zero_histories(out: dict) -> None:
    """Drop histories that only contain parser-produced zero placeholders."""
    for key in ("revenue_history", "net_profit_history"):
        values = out.get(key) or []
        if values and not any(abs(_to_float(value)) > 1e-9 for value in values):
            out.pop(key, None)
            out.setdefault("_zero_history_dropped", []).append(key)


def _apply_operating_cash_flow(out: dict, df_cf) -> None:
    """Attach operating cash-flow fields using 亿 units.

    This is OCF, not true FCF. Keep the naming explicit so trap-detector and
    investor rules can judge cash-profit matching without mistaking it for
    free cash flow after capex.
    """
    if df_cf is None or df_cf.empty or "经营活动产生的现金流量净额" not in df_cf.columns:
        return

    ocf_history = [_to_yi(v) for v in df_cf["经营活动产生的现金流量净额"].tolist()]
    ocf_history = [v for v in ocf_history if v != 0]
    if not ocf_history:
        return

    ocf_latest = ocf_history[0]
    out["ocf"] = f"{ocf_latest:.1f}亿"
    out["operating_cash_flow"] = out["ocf"]
    out["operating_cash_flow_yi"] = round(ocf_latest, 2)
    out["ocf_history"] = ocf_history[:6]

    np_latest = (out.get("net_profit_history") or [0])[-1]
    if np_latest:
        ratio = round(ocf_latest / np_latest, 2)
        out["ocf_to_net_income_ratio"] = ratio
        out.setdefault("financial_health", {})["ocf_to_net_income_ratio"] = ratio
        out.setdefault("financial_health", {})["fcf_margin"] = round(ratio * 100, 1)


def _a_share_balance_sheet(df, as_of: date | None = None) -> dict:
    """Use one eligible statement row. Amounts are in CNY 100 million."""
    import pandas as pd

    if df is None or df.empty or "REPORT_DATE" not in df.columns:
        return {}
    cutoff = as_of or datetime.now(ZoneInfo("Asia/Shanghai")).date()

    def parse_day(value):
        return pd.to_datetime(str(value), errors="coerce", format="mixed", utc=True)

    rows = df.copy()
    rows["_report"] = rows["REPORT_DATE"].map(parse_day)
    valid = rows["_report"].notna() & (rows["_report"].dt.date <= cutoff)
    notice_col = next((key for key in ("NOTICE_DATE", "PUBLISH_DATE") if key in rows), None)
    if notice_col:
        rows["_notice"] = rows[notice_col].map(parse_day)
        valid &= rows["_notice"].notna() & (rows["_notice"].dt.date <= cutoff)
    elif as_of is not None:
        return {}  # A historical cutoff requires publication evidence.
    rows = rows.loc[valid]
    if rows.empty:
        return {}
    newest = rows.loc[rows["_report"].eq(rows["_report"].max())]
    if notice_col:
        newest = newest.loc[newest["_notice"].eq(newest["_notice"].max())]
    fields = {
        "cash": ("MONETARYFUNDS",),
        "total_liabilities": ("TOTAL_LIABILITIES",),
        "equity": ("TOTAL_PARENT_EQUITY",),
    }
    debt_fields = {
        "short_borrowings": ("SHORT_LOAN",),
        "long_borrowings": ("LONG_LOAN",),
        "bonds_payable": ("BOND_PAYABLE",),
        "current_portion": ("NONCURRENT_LIAB_1YEAR",),
        "lease_liabilities": ("LEASE_LIAB", "LEASE_LIABILITIES"),
    }

    def same_value(aliases):
        for key in aliases:
            if key in newest:
                values = {_to_float_or_none(value) for value in newest[key]}
                if values != {None}:
                    return values.pop() if len(values) == 1 else None
        return None

    result = {"balance_sheet_date": newest["_report"].iloc[0].date().isoformat()}
    if notice_col:
        result["balance_sheet_notice_date"] = newest["_notice"].iloc[0].date().isoformat()
    for name, aliases in fields.items():
        value = same_value(aliases)
        if value is not None:
            result[name] = round(value / 1e8, 2)
    debt = {key: same_value(aliases) for key, aliases in debt_fields.items()}
    result["debt_components_yi"] = {key: round(value / 1e8, 2) for key, value in debt.items()
                                    if value is not None and value >= 0}
    result["debt_missing_components"] = [key for key, value in debt.items() if value is None or value < 0]
    if not result["debt_missing_components"]:
        result["total_debt"] = round(sum(debt.values()) / 1e8, 2)
        result["debt_basis"] = "reported_borrowings_bonds_current_portion_leases"
    return result


def _fetch_a_share(ti) -> dict:
    out: dict = {}
    code = ti.code

    # ─── 1. 历年关键指标 (stock_financial_abstract_ths 或 stock_financial_abstract)
    try:
        df_abs = ak.stock_financial_abstract(symbol=code)
        if df_abs is not None and not df_abs.empty:
            # 该接口一列是 "指标", 后面几列是报告期
            period_cols = [c for c in df_abs.columns if c not in ("选项", "指标")]
            # 最近 6 个年报 (按季度倒序)
            period_cols_annual = [c for c in period_cols if str(c).endswith("1231")][:6]
            period_cols_annual = sorted(period_cols_annual)  # 旧 -> 新

            def _row(keyword: str) -> list:
                row = df_abs[df_abs["指标"].astype(str).str.contains(keyword, na=False, regex=False)]
                if row.empty:
                    return []
                return [_to_yi(row[c].iloc[0]) for c in period_cols_annual]

            out["revenue_history"] = _row("营业总收入")
            out["net_profit_history"] = _row("归属于母公司所有者的净利润") or _row("净利润")
            out["financial_years"] = [str(c)[:4] for c in period_cols_annual]
            _drop_all_zero_histories(out)
    except Exception as e:
        out["_abstract_error"] = str(e)

    # ─── 2. 加权 ROE 序列 (stock_financial_analysis_indicator)
    try:
        df_ind = ak.stock_financial_analysis_indicator(symbol=code, start_year="2018")
        if df_ind is not None and not df_ind.empty:
            date_col = "日期" if "日期" in df_ind.columns else df_ind.columns[0]
            df_ind = df_ind.sort_values(date_col)
            # filter to year-end rows (12-31)
            df_annual = df_ind[df_ind[date_col].astype(str).str.endswith("12-31")]
            if df_annual.empty:
                df_annual = df_ind

            for col_key, target in [
                ("加权净资产收益率(%)", "roe_history"),
                ("净资产收益率加权(%)", "roe_history"),
                ("ROE", "roe_history"),
            ]:
                if col_key in df_ind.columns:
                    out[target] = [_to_float(v) for v in df_annual[col_key].tail(6).tolist()]
                    break

            last = df_ind.iloc[-1]
            last_annual = df_annual.iloc[-1]
            revenue_yoy, revenue_yoy_period, revenue_yoy_column = _latest_reported_revenue_growth(
                df_ind, date_col
            )
            if revenue_yoy is not None:
                out["revenue_growth_yoy"] = round(revenue_yoy, 2)
                out["revenue_growth"] = f"{revenue_yoy:+.1f}%"
                out["revenue_growth_period"] = revenue_yoy_period
                out["revenue_growth_basis"] = "reported_yoy"
                out["revenue_growth_source"] = (
                    f"akshare.stock_financial_analysis_indicator:{revenue_yoy_column}"
                )
            # Financial health
            health = {}
            for src_key, dst_key, source_row in [
                ("流动比率", "current_ratio", last),
                ("资产负债率(%)", "debt_ratio", last),
                ("总资产净利率(%)", "roic", last_annual),
                ("销售净利率(%)", "net_margin_pct", last_annual),
            ]:
                if src_key in df_ind.columns:
                    v = _to_float(source_row.get(src_key))
                    if v:
                        health[dst_key] = v
            if health:
                out["financial_health"] = health

            # Net margin / ROE 汇总 summary strings
            if "加权净资产收益率(%)" in df_ind.columns:
                out["roe"] = f"{_to_float(last_annual['加权净资产收益率(%)']):.1f}%"
                out["roe_mrq"] = f"{_to_float(last['加权净资产收益率(%)']):.1f}%"
            if "销售净利率(%)" in df_ind.columns:
                out["net_margin"] = f"{_to_float(last_annual['销售净利率(%)']):.1f}%"
            out["financial_period"] = str(last_annual.get(date_col))[:10]

            # v3.8.0 · DuPont 杜邦分解 · ROE = 净利率 × 总资产周转率 × 权益乘数
            # 价值派(巴菲特/张磊)看 ROE 的"质量来源"：margin 驱动=高质量 · 纯杠杆驱动=风险
            try:
                _dp_nm = _to_float(last_annual.get("销售净利率(%)")) if "销售净利率(%)" in df_ind.columns else None
                _dp_to = _to_float(last_annual.get("总资产周转率(次)")) if "总资产周转率(次)" in df_ind.columns else None
                _dp_dr = _to_float(last_annual.get("资产负债率(%)")) if "资产负债率(%)" in df_ind.columns else None
                _dp_em = (100.0 / (100.0 - _dp_dr)) if (_dp_dr not in (None, 0) and _dp_dr < 100) else None
                if _dp_nm is not None and _dp_to is not None and _dp_em is not None:
                    _dp_roe = _dp_nm * _dp_to * _dp_em  # net_margin% × turnover × em → ROE%
                    # 质量判定：净利率贡献占比 = 看 ROE 多大程度靠"赚钱能力"而非"借钱放大"
                    _margin_lever_ratio = _dp_nm / (_dp_em * 10) if _dp_em else 0  # 经验比例
                    out["dupont"] = {
                        "net_margin_pct": round(_dp_nm, 2),
                        "asset_turnover": round(_dp_to, 3),
                        "equity_multiplier": round(_dp_em, 2),
                        "roe_reconstructed_pct": round(_dp_roe, 2),
                        # 质量标签：权益乘数 >2.5(高杠杆) 且净利率偏低 → leverage-driven(风险)
                        "roe_quality": (
                            "leverage_driven" if (_dp_em >= 2.5 and _dp_nm < 10)
                            else "margin_driven" if _dp_nm >= 15
                            else "balanced"
                        ),
                    }
            except Exception:
                pass
    except Exception as e:
        out["_indicator_error"] = str(e)

    # Balance-sheet availability does not depend on the separate ROE endpoint.
    try:
        exchange = ti.full.split(".")[-1].upper()
        if exchange in {"SH", "SZ", "BJ"}:
            df_bs = ak.stock_balance_sheet_by_report_em(symbol=f"{exchange}{code}")
            bs = _a_share_balance_sheet(df_bs)
            if bs:
                out.setdefault("financial_health", {}).update(bs)
    except Exception as e:
        out["_balance_sheet_error"] = str(e)[:80]

    if not out.get("roe_history"):
        mx_roe = _fetch_roe_history_via_mx(code, getattr(ti, "raw", "") or "")
        if mx_roe.get("roe_history"):
            out["roe_history"] = mx_roe["roe_history"]
            if mx_roe.get("financial_years") and not out.get("financial_years"):
                out["financial_years"] = mx_roe["financial_years"]
            if mx_roe.get("roe") and not out.get("roe"):
                out["roe"] = mx_roe["roe"]
            out["_roe_source"] = "mx_api"
            out.pop("_indicator_error", None)

    if not out.get("financial_health"):
        mx_health = _fetch_financial_health_via_mx(code, getattr(ti, "raw", "") or "")
        if mx_health:
            out["financial_health"] = mx_health
            out["_financial_health_source"] = "mx_api"
            if not out.get("net_margin") and mx_health.get("net_margin_pct") is not None:
                out["net_margin"] = f"{mx_health['net_margin_pct']:.1f}%"

    # ─── 3. 营收增速 summary
    try:
        rh = out.get("revenue_history") or []
        if "revenue_growth_yoy" not in out and len(rh) >= 2 and rh[-2]:
            growth = (rh[-1] - rh[-2]) / rh[-2] * 100
            out["revenue_growth_yoy"] = round(growth, 2)
            out["revenue_growth"] = f"{growth:+.1f}%"
            years = out.get("financial_years") or []
            out["revenue_growth_period"] = str(years[-1]) if years else None
            out["revenue_growth_basis"] = "annual_yoy"
            out["revenue_growth_source"] = "derived:revenue_history"
    except Exception:
        pass

    # ─── 4. 现金流 (经营现金流/净利)
    try:
        df_cf = ak.stock_cash_flow_sheet_by_report_em(symbol=f"{'SZ' if ti.full.endswith('SZ') else 'SH'}{code}")
        _apply_operating_cash_flow(out, df_cf)
    except Exception as e:
        out["_cash_flow_error"] = str(e)

    # ─── 5. 分红历史
    try:
        df_div = ak.stock_history_dividend_detail(symbol=code, indicator="分红")
        if df_div is not None and not df_div.empty:
            # 取近 5 年，按年份聚合（同一年可能多次分红）
            from collections import defaultdict
            by_year: dict[str, float] = defaultdict(float)
            for _, row in df_div.head(30).iterrows():
                date_str = str(row.get("公告日期", row.get("除权除息日", "")))
                year = date_str[:4] if date_str and len(date_str) >= 4 else ""
                amount = _to_float(row.get("派息", row.get("现金分红-派息(税前)(元/10股)", 0)))
                if year and amount:
                    by_year[year] += amount
            if by_year:
                years_sorted = sorted(by_year.keys())[-5:]
                out["dividend_years"] = years_sorted
                out["dividend_amounts"] = [round(by_year[y], 2) for y in years_sorted]
                # dividend yield ~ 自算，暂取占比近似，真实算法需要当年年末价格
                out["dividend_yields"] = [round(by_year[y] / 20, 2) for y in years_sorted]  # 非常粗略，生产环境应该用年末价
    except Exception as e:
        out["_dividend_error"] = str(e)

    # v3.4.2 · BaoStock 兜底（Schannel TLS / 网络受限场景）
    # 当 akshare 链路全挂时（roe/net_margin/revenue_history 都空）· 用 baostock 季报数据补齐.
    # 触发条件：核心字段缺失 + baostock 可用.
    needs_fallback = (
        not out.get("roe") and not out.get("revenue_history") and not out.get("net_margin")
    )
    if needs_fallback:
        try:
            import baostock as _bs
            from datetime import datetime as _dt
            lg = _bs.login()
            if lg.error_code == "0":
                bs_code = ("sh." if code.startswith(("60", "68", "5", "9")) else "sz.") + code
                cur_year = _dt.now().year
                rows = []
                for y in range(cur_year - 5, cur_year + 1):
                    for q in (1, 2, 3, 4):
                        rs = _bs.query_profit_data(code=bs_code, year=y, quarter=q)
                        while rs.error_code == "0" and rs.next():
                            rows.append(rs.get_row_data())
                _bs.logout()
                if rows:
                    fields = ["code", "pubDate", "statDate", "roeAvg", "npMargin",
                              "gpMargin", "netProfit", "epsTTM", "MBRevenue", "totalShare"]
                    # 按报告期排序 · 拿最新
                    rec = [dict(zip(fields, r)) for r in rows]
                    rec.sort(key=lambda r: r.get("statDate", ""))
                    # ROE 历史（年报 · 季报每年取最后一个）
                    annual = {}
                    for r in rec:
                        sd = r.get("statDate", "")
                        if sd.endswith("-12-31"):
                            try:
                                annual[sd[:4]] = round(float(r["roeAvg"]) * 100, 2)
                            except (TypeError, ValueError):
                                pass
                    if annual:
                        out["roe_history"] = [annual[y] for y in sorted(annual.keys())[-6:]]
                    # 营收历史（同样取年报 · MBRevenue 转亿）
                    rev_annual = {}
                    for r in rec:
                        sd = r.get("statDate", "")
                        if sd.endswith("-12-31"):
                            try:
                                rev_annual[sd[:4]] = round(float(r["MBRevenue"]) / 1e8, 2)
                            except (TypeError, ValueError):
                                pass
                    if rev_annual:
                        out["revenue_history"] = [rev_annual[y] for y in sorted(rev_annual.keys())[-6:]]
                    # 最新一期 · 综合 ROE / 净利率 / 毛利率
                    last = rec[-1]
                    if last.get("roeAvg") and not out.get("roe"):
                        try:
                            out["roe"] = f"{float(last['roeAvg']) * 100:.1f}%"
                        except (TypeError, ValueError):
                            pass
                    if last.get("npMargin") and not out.get("net_margin"):
                        try:
                            out["net_margin"] = f"{float(last['npMargin']) * 100:.1f}%"
                        except (TypeError, ValueError):
                            pass
                    if last.get("gpMargin") and not out.get("gross_margin"):
                        try:
                            out["gross_margin"] = f"{float(last['gpMargin']) * 100:.1f}%"
                        except (TypeError, ValueError):
                            pass
                    # 营收增长（最近 2 年）
                    rh = out.get("revenue_history") or []
                    if len(rh) >= 2 and rh[-2] and not out.get("revenue_growth"):
                        growth = (rh[-1] - rh[-2]) / rh[-2] * 100
                        out["revenue_growth"] = f"{growth:+.1f}%"
                    out["_baostock_fallback"] = "fetch_financials 通过 baostock 补齐 · Schannel TLS 受限场景"
        except Exception as _e:
            out["_baostock_err"] = f"{type(_e).__name__}: {str(_e)[:80]}"

    return out


def _fetch_hk(ti) -> dict:
    """v2.7.2 · 港股财报 — 之前 HK 分支直接返回 {}，导致 1_financials 完全空。

    数据源: akshare.stock_financial_hk_analysis_indicator_em
      返回 9 年年度指标，含 ROE_AVG / ROE_YEARLY / ROIC_YEARLY / DEBT_ASSET_RATIO
      / CURRENT_RATIO / GROSS_PROFIT_RATIO / OPERATE_INCOME / HOLDER_PROFIT /
      OPERATE_INCOME_YOY / HOLDER_PROFIT_YOY / NET_PROFIT_RATIO / BASIC_EPS
      / PER_NETCASH_OPERATE.
    """
    code5 = ti.code.zfill(5)
    out: dict = {}
    try:
        df = ak.stock_financial_hk_analysis_indicator_em(symbol=code5, indicator="年度")
        if df is None or df.empty:
            return {}
        # 按年份升序，取最近 6 年
        df = df.sort_values("REPORT_DATE").tail(6).reset_index(drop=True)

        years = [str(d)[:4] for d in df["REPORT_DATE"].tolist()]
        out["financial_years"] = years

        def _col(name, div=1.0, ndigits=2):
            if name not in df.columns:
                return []
            vals = []
            for v in df[name].tolist():
                try:
                    vals.append(round(float(v) / div, ndigits))
                except (TypeError, ValueError):
                    vals.append(None)
            return vals

        # OPERATE_INCOME 和 HOLDER_PROFIT 以 元 为单位，折算亿
        out["revenue_history"] = _col("OPERATE_INCOME", div=1e8, ndigits=2)
        out["net_profit_history"] = _col("HOLDER_PROFIT", div=1e8, ndigits=2)
        out["roe_history"] = _col("ROE_AVG", ndigits=2)
        out["gross_margin_history"] = _col("GROSS_PROFIT_RATIO", ndigits=2)
        out["net_margin_history"] = _col("NET_PROFIT_RATIO", ndigits=2)

        last = df.iloc[-1].to_dict()

        def _last_pct(key, default="—"):
            v = last.get(key)
            try:
                return f"{float(v):.1f}%"
            except (TypeError, ValueError):
                return default

        out["roe"] = _last_pct("ROE_AVG")
        out["roic"] = _last_pct("ROIC_YEARLY")
        out["net_margin"] = _last_pct("NET_PROFIT_RATIO")
        out["gross_margin"] = _last_pct("GROSS_PROFIT_RATIO")

        # 营收增速（最后一年官方 YoY）
        revenue_yoy = _to_float_or_none(last.get("OPERATE_INCOME_YOY"))
        if revenue_yoy is not None:
            out["revenue_growth_yoy"] = round(revenue_yoy, 2)
            out["revenue_growth"] = f"{revenue_yoy:+.1f}%"
            out["revenue_growth_period"] = str(last.get("REPORT_DATE"))[:10]
            out["revenue_growth_basis"] = "reported_yoy"
            out["revenue_growth_source"] = (
                "akshare.stock_financial_hk_analysis_indicator_em:OPERATE_INCOME_YOY"
            )
        else:
            out["revenue_growth"] = "—"
        try:
            out["profit_growth"] = f"{float(last.get('HOLDER_PROFIT_YOY', 0)):.1f}%"
        except (TypeError, ValueError):
            out["profit_growth"] = "—"

        # financial_health 子结构与 A 股保持一致
        try:
            out["financial_health"] = {
                "debt_ratio": round(float(last.get("DEBT_ASSET_RATIO") or 0), 1),
                "current_ratio": round(float(last.get("CURRENT_RATIO") or 0), 2),
                "roic": round(float(last.get("ROIC_YEARLY") or 0), 2),
                "fcf_margin": None,  # HK 年报未直接给 FCF margin
            }
        except Exception:
            pass

        # EPS / BPS
        try:
            out["eps"] = round(float(last.get("BASIC_EPS") or 0), 3)
        except Exception:
            pass
        try:
            out["bps"] = round(float(last.get("BPS") or 0), 2)
        except Exception:
            pass

        out["currency"] = str(last.get("CURRENCY") or "HKD")
    except Exception as e:
        out["_hk_indicator_error"] = f"{type(e).__name__}: {e}"

    # 港股派息（派息记录需要另一个 API；akshare 覆盖有限，暂不强制）
    return out


def _period_date(col) -> tuple[datetime | None, str]:
    label = str(col)[:10]
    try:
        return datetime.fromisoformat(label), label
    except ValueError:
        return None, label


def _financial_row(df, candidates: list[str]) -> str | None:
    if df is None or df.empty:
        return None
    return next((r for r in candidates if r in df.index), None)


def _annual_history(df, candidates: list[str]) -> tuple[list[float], list[str], datetime | None, str | None]:
    row = _financial_row(df, candidates)
    if not row:
        return [], [], None, None
    points = []
    for col in df.columns:
        dt, label = _period_date(col)
        raw = df.loc[row, col]
        val = _to_float(raw)
        if val:
            points.append((dt or datetime.min, label, round(val / 1e8, 2)))
    points.sort(key=lambda p: p[0])
    if not points:
        return [], [], None, None
    values = [p[2] for p in points]
    years = [p[1][:4] for p in points]
    latest_dt = points[-1][0] if points[-1][0] != datetime.min else None
    latest_label = points[-1][1]
    return values, years, latest_dt, latest_label


def _quarterly_ttm(df, candidates: list[str]) -> tuple[float | None, datetime | None, str | None]:
    row = _financial_row(df, candidates)
    if not row:
        return None, None, None
    points = []
    for col in df.columns:
        dt, label = _period_date(col)
        raw = df.loc[row, col]
        val = _to_float(raw)
        if dt and val:
            points.append((dt, label, val))
    points.sort(key=lambda p: p[0], reverse=True)
    if len(points) < 4:
        return None, None, None
    latest_four = points[:4]
    return round(sum(p[2] for p in latest_four) / 1e8, 2), latest_four[0][0], latest_four[0][1]


def _apply_financial_staleness(out: dict, latest_dt: datetime | None) -> None:
    if latest_dt is None:
        return
    days = (datetime.now() - latest_dt).days
    if days > 180:
        out["financial_staleness_days"] = days
        out["financial_staleness_warning"] = (
            f"stale financials: latest period {out.get('financial_period')} is {days} days old"
        )


def _fetch_us(ti) -> dict:
    try:
        import yfinance as yf
    except ImportError:
        return {}
    try:
        from lib.global_peers import to_yahoo_symbol
        t = yf.Ticker(to_yahoo_symbol(ti))
        fin = t.financials  # annual statements
        qfin = getattr(t, "quarterly_financials", None)
        bs = t.balance_sheet
        cf = t.cashflow
        info = t.info or {}
        out: dict = {}
        if fin is not None and not fin.empty:
            rev_hist, years, latest_dt, latest_label = _annual_history(fin, ["Total Revenue", "TotalRevenue"])
            np_hist, np_years, np_latest_dt, np_latest_label = _annual_history(
                fin, ["Net Income", "NetIncome", "Net Income Common Stockholders"]
            )
            if rev_hist:
                out["revenue_history"] = rev_hist
            if np_hist:
                out["net_profit_history"] = np_hist
            out["financial_years"] = years or np_years
            latest_dt = max([d for d in (latest_dt, np_latest_dt) if d], default=None)
            latest_label = latest_label or np_latest_label
            if latest_label:
                out["financial_period"] = latest_label
                out["financial_basis"] = "annual"

            rev_ttm, rev_q_dt, rev_q_label = _quarterly_ttm(qfin, ["Total Revenue", "TotalRevenue"])
            np_ttm, np_q_dt, np_q_label = _quarterly_ttm(
                qfin, ["Net Income", "NetIncome", "Net Income Common Stockholders"]
            )
            q_dt = max([d for d in (rev_q_dt, np_q_dt) if d], default=None)
            q_label = rev_q_label or np_q_label
            if q_dt and (latest_dt is None or q_dt > latest_dt) and (rev_ttm is not None or np_ttm is not None):
                if rev_ttm is not None:
                    out["revenue_ttm"] = rev_ttm
                if np_ttm is not None:
                    out["net_profit_ttm"] = np_ttm
                out["financial_period"] = q_label
                out["financial_basis"] = "TTM"
                latest_dt = q_dt

            revenue_growth = info.get("revenueGrowth")
            if revenue_growth is not None and math.isfinite(float(revenue_growth)):
                out["revenue_growth_yoy"] = round(float(revenue_growth) * 100, 2)
                out["revenue_growth_period"] = q_label or latest_label
                out["revenue_growth_basis"] = "reported_yoy"
                out["revenue_growth_source"] = "yfinance.info:revenueGrowth"
            earnings_growth = info.get("earningsGrowth")
            if earnings_growth is not None and math.isfinite(float(earnings_growth)):
                out["net_profit_growth_yoy"] = round(float(earnings_growth) * 100, 2)
                out["net_profit_growth_period"] = q_label or latest_label
                out["net_profit_growth_basis"] = "reported_yoy"
                out["net_profit_growth_source"] = "yfinance.info:earningsGrowth"

            _apply_financial_staleness(out, latest_dt)
        out["roe"] = f"{info.get('returnOnEquity', 0) * 100:.1f}%" if info.get("returnOnEquity") else "—"
        out["net_margin"] = f"{info.get('profitMargins', 0) * 100:.1f}%" if info.get("profitMargins") else "—"

        # v3.9.4 · 从资产负债表补 net-debt bridge（此前 total_debt/cash 恒缺 → DCF 把 EV 当股权价值）
        if bs is not None and not bs.empty:
            def _latest_bs_value(row_label: str):
                """取某行标签的最新一期非空值 · yfinance 列是 Timestamp(新→旧) · 行标签是 str"""
                if row_label not in bs.index:
                    return None
                _ser = bs.loc[row_label]
                for _v in _ser:  # 列从最新到最旧 · 取第一个非空
                    if _to_float(_v):
                        return _v
                return None

            _debt_row = _financial_row(bs, ["Total Debt", "TotalDebt", "Long Term Debt And Capital Lease Obligations"])
            _cash_row = _financial_row(bs, ["Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments"])
            if _debt_row is not None:
                _debt_last = _latest_bs_value(_debt_row)
                if _to_float(_debt_last):
                    out.setdefault("financial_health", {})["total_debt"] = round(_to_float(_debt_last) / 1e8, 2)
            if _cash_row is not None:
                _cash_last = _latest_bs_value(_cash_row)
                if _to_float(_cash_last):
                    out.setdefault("financial_health", {})["cash"] = round(_to_float(_cash_last) / 1e8, 2)
        return out
    except Exception:
        return {}


def _fetch_via_wmshare(ti) -> tuple[dict, str]:
    from lib.providers import try_chain
    from lib.providers.research_contract import validate_financials_contract

    method = {"A": "fetch_financials_a", "H": "fetch_financials_hk", "U": "fetch_financials_us"}[ti.market]
    return try_chain(method, "financials", ti.market, code=ti.full,
                     validate=validate_financials_contract)


def main(ticker: str) -> dict:
    ti = parse_ticker(ticker)
    data = None
    wmshare_source = None
    wmshare_error = None
    try:
        from lib.providers import configured_order
        if ti.market in ("A", "H", "U") and configured_order("financials"):
            try:
                data, wmshare_source = _fetch_via_wmshare(ti)
            except Exception as e:
                wmshare_error = f"{type(e).__name__}: {e}"[:160]
                data = None
    except Exception:
        data = None
    if data is None:
        try:
            if ti.market == "A":
                data = _fetch_a_share(ti)
            elif ti.market not in ("A", "H"):
                data = _fetch_us(ti)
            elif ti.market == "H":
                data = _fetch_hk(ti)
            else:
                data = {}
            error = None
        except Exception as e:
            data = {}
            error = f"{type(e).__name__}: {e}"
            traceback.print_exc(file=sys.stderr)
    else:
        error = None

    source_by_market = {
        "A": "akshare:stock_financial_abstract + indicator + cash_flow + dividend_detail",
        "H": "akshare:stock_financial_hk_report_em",
        "U": "yfinance:financials + quarterly_financials + balance_sheet + info",
    }
    if wmshare_source:
        source = f"wmshare:{data.get('_wmshare_source', wmshare_source)}" if isinstance(data, dict) else f"wmshare:{wmshare_source}"
    else:
        source = source_by_market.get(ti.market, "unknown")
    if wmshare_error and not data:
        error = (error + "; " if error else "") + f"wmshare fallback: {wmshare_error}"
    return {
        "ticker": ti.full,
        "data": data,
        "source": source,
        "fallback": not bool(data),
        "error": error,
    }


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else "002273.SZ"
    print(json.dumps(main(arg), ensure_ascii=False, indent=2, default=str))
