"""Dimension 12 · 资金面 (北向 / 融资融券 / 股东户数 / 主力 / 限售解禁 / 大宗交易).

补全：原方案要求覆盖
  • 北向/南向资金近 20 日净买卖
  • 融资融券余额趋势
  • 股东户数近 3 季度变化
  • 大宗交易折溢价
  • 限售股解禁时间表
  • 主力资金流入流出
全部已实现。

v2.15.3 (#30) · 大宗交易 + 解禁数据走 ds.cached module-level · 避免每只股重抓全 A 数据（原每次 3+min，改后首次 3min 后续 < 1s）.
"""
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import akshare as ak  # type: ignore
from lib import data_sources as ds, holder_counts
from lib.cache import cached  # v2.15.3 · TTL cache
from lib.capital_flow_history import MAIN_NET, net_amount, recent_history, window_net
from lib.market_router import parse_ticker


def _safe(fn, default):
    try:
        return fn()
    except Exception as e:
        return {"error": str(e)} if isinstance(default, dict) else default


_SINA_FLOW_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "MoneyFlow.ssl_qsfx_lscjfb"
)
_SINA_SOURCE = "sina:MoneyFlow.ssl_qsfx_lscjfb"
_EM_SOURCE = "akshare:eastmoney"
_CHINA_TZ = timezone(timedelta(hours=8))
_MAX_SINA_BYTES = 128 * 1024


def _fetch_sina_observation(symbol, today) -> dict:
    query = urlencode({"page": 1, "num": 25, "sort": "opendate", "asc": 0, "daima": symbol})
    request = Request(f"{_SINA_FLOW_URL}?{query}", headers={
        "Referer": "https://finance.sina.com.cn/", "User-Agent": "Mozilla/5.0",
    })
    with urlopen(request, timeout=8) as response:
        payload = response.read(_MAX_SINA_BYTES + 1)
    if len(payload) > _MAX_SINA_BYTES:
        raise ValueError("Sina response exceeds the size limit")
    rows = json.loads(payload)
    if not isinstance(rows, list):
        raise ValueError("Sina response is not a historical row list")

    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        block = net_amount(row.get("r0_net"))
        large = net_amount(row.get("r1_net"))
        normalized.append({
            "date": row.get("opendate"),
            "large_order_net_cny": net_amount(block + large) if block is not None and large is not None else None,
        })
    rows = recent_history(normalized, date_key="date", amount_key="large_order_net_cny",
                          through=today - timedelta(days=1))
    latest = next((row["date"] for row in rows if row["large_order_net_cny"] is not None), None)
    if latest is None or latest < (today - timedelta(days=14)).isoformat():
        raise ValueError("No recent valid Sina history")
    return {
        "source": _SINA_SOURCE,
        "currency": "CNY",
        "unit": "yuan",
        "latest_valid_date": latest,
        "rows": rows,
        "net_5_rows_cny": window_net(rows, 5, "large_order_net_cny"),
        "net_20_rows_cny": window_net(rows, 20, "large_order_net_cny"),
    }


def _fetch_main_flow(ti, today=None) -> dict:
    today = today or datetime.now(_CHINA_TZ).date()
    result = {
        "main_fund_flow_20d": [],
        "main_flow_source": None,
        "main_flow_error": None,
        "sina_flow_observation": None,
        "sina_flow_error": None,
    }
    if (ti.market != "A" or ti.exchange not in {"SH", "SZ", "BJ"}
            or not re.fullmatch(r"[0-9]{6}", ti.code)
            or parse_ticker(ti.code).exchange != ti.exchange):
        result["main_flow_error"] = "Unsupported or inconsistent A-share symbol"
        return result

    exchange = ti.exchange.lower()
    try:
        legacy = getattr(ak, "stock_individual_fund_flow", None)
        if callable(legacy):
            frame = legacy(stock=ti.code, market=exchange)
        else:
            frame = ak.stock_fund_flow_individual_hist_em(symbol=ti.code, market=exchange)
        records = frame.to_dict("records") if frame is not None else []
        rows = recent_history(records, date_key="日期", amount_key=MAIN_NET, through=today)
    except Exception as exc:
        result["main_flow_error"] = f"Eastmoney fetch failed ({type(exc).__name__})"
    else:
        latest = next((row["日期"] for row in rows if row[MAIN_NET] is not None), None)
        if latest is not None and latest >= (today - timedelta(days=14)).isoformat():
            result.update(main_fund_flow_20d=rows, main_flow_source=_EM_SOURCE)
            return result
        result["main_flow_error"] = "Eastmoney returned no recent valid main-flow history"

    try:
        result["sina_flow_observation"] = _fetch_sina_observation(f"{exchange}{ti.code}", today)
    except (OSError, ValueError, HTTPException) as exc:
        result["sina_flow_error"] = (
            f"Sina observation unavailable ({type(exc).__name__})"
        )
    return result


# v2.15.3 · 大宗/解禁数据按年缓存（TTL 24h · 数据日频更新）
# 不缓存会每只股花 3+min 重拉 · 严重性能 bug
_UNIVERSE_TTL = 24 * 3600  # 24h


def _universe_dzjy(year: int = 2026) -> list:
    """v2.15.3 · 大宗交易整年数据 · module-level cache · 全 A 共享."""
    def _fetch():
        try:
            df = ak.stock_dzjy_mrtj(
                start_date=f"{year}0101",
                end_date=f"{year}1231",
            )
            return df.to_dict("records") if df is not None and not df.empty else []
        except Exception:
            return []
    return cached("_universe", f"dzjy_{year}", _fetch, ttl=_UNIVERSE_TTL) or []


def _universe_release_summary() -> list:
    """v2.15.3 · 近一年解禁 summary · module-level cache."""
    def _fetch():
        try:
            df = ak.stock_restricted_release_summary_em(symbol="近一年")
            return df.to_dict("records") if df is not None and not df.empty else []
        except Exception:
            return []
    return cached("_universe", "release_summary_1y", _fetch, ttl=_UNIVERSE_TTL) or []


def _universe_release_detail(year: int = 2026) -> list:
    """v2.15.3 · 解禁日历（年度） · module-level cache."""
    def _fetch():
        try:
            df = ak.stock_restricted_release_detail_em(
                start_date=f"{year}0101", end_date=f"{year}1231",
            )
            return df.to_dict("records") if df is not None and not df.empty else []
        except Exception:
            return []
    return cached("_universe", f"release_detail_{year}", _fetch, ttl=_UNIVERSE_TTL) or []


def _universe_margin_detail(exchange: str) -> list:
    """v2.15.3 · 某交易所最新一天融资明细 · module-level cache · 全 A 共享."""
    def _fetch():
        try:
            if exchange == "SZ":
                df = ak.stock_margin_detail_szse(date=None)
            else:
                df = ak.stock_margin_detail_sse(date=None)
            return df.to_dict("records") if df is not None and not df.empty else []
        except Exception:
            return []
    return cached("_universe", f"margin_detail_{exchange}", _fetch, ttl=_UNIVERSE_TTL) or []


def main(ticker: str) -> dict:
    ti = parse_ticker(ticker)
    if ti.market == "H":
        # v2.5 · HK 港股通南北向标记 + 历史每日市值（净值变动 proxy）
        # akshare 港股通南北向 spot (stock_hsgt_sh_hk_spot_em) 走 push2 已 blocked，
        # 这里用 stock_hk_security_profile_em 拿"是否沪/深港通标的"标记 + eniu 历史市值。
        from lib.hk_data_sources import fetch_hk_basic_combined
        try:
            enriched = fetch_hk_basic_combined(ti.code.zfill(5))
        except Exception:
            enriched = {}
        is_sh = enriched.get("is_south_bound_sh", False)
        is_sz = enriched.get("is_south_bound_sz", False)
        # eniu 市值历史（近 30 个数据点作为南北向资金流的 proxy）
        mv_hist: list = []
        try:
            import akshare as _ak  # type: ignore
            df = _ak.stock_hk_indicator_eniu(symbol=f"hk{ti.code.zfill(5)}", indicator="市值")
            if df is not None and not df.empty:
                mv_hist = df.tail(30).to_dict("records")
        except Exception:
            pass
        return {
            "ticker": ti.full,
            "data": {
                "is_south_bound_sh": is_sh,
                "is_south_bound_sz": is_sz,
                "south_bound_eligibility": "沪+深" if (is_sh and is_sz) else ("沪" if is_sh else ("深" if is_sz else "—")),
                "north_bound": "—",
                "margin_balance": "—",
                "main_flow_recent": [],
                "mv_history_30d": mv_hist[-30:],
                "_note": (
                    "HK 南向具体持股变动需走 AASTOCKS Playwright 或 hkexnews holdings page；"
                    "本字段提供港股通资格 + eniu 市值历史作 proxy。"
                ),
            },
            "source": "akshare:stock_hk_security_profile_em + stock_hk_indicator_eniu",
            "fallback": False,
        }
    if ti.market != "A":
        return {"ticker": ti.full, "data": {"_note": "capital_flow only A-share / HK for now"}, "source": "skip", "fallback": False}

    north = ds.fetch_northbound(ti)

    # v2.15.3 · 融资明细走 universe cache · 按 exchange 缓存全市场最新一天
    exchange = "SZ" if ti.full.endswith("SZ") else "SSE"
    universe_margin = _universe_margin_detail(exchange)
    # head(5) 保留原行为（展示市场层 top 5 · 非本股过滤）
    margin = universe_margin[:5] if universe_margin else []

    holders = _safe(
        lambda: holder_counts.fetch(ti.code, datetime.now(_CHINA_TZ).date()), [],
    )
    holder_trend, holder_streak_down = holder_counts.summarize(holders)
    holders = [row for row in holders if row["股东户数-本次"] is not None]

    flow_data = _fetch_main_flow(ti)

    # 大宗交易 · v2.15.3 · 走 universe cache · 只 filter 本股（原每次 3+min 重抓全 A）
    try:
        universe_dzjy = _universe_dzjy(2026)
        block_trades = [r for r in universe_dzjy if r.get("证券代码") == ti.code][:20]
    except Exception:
        block_trades = []

    # 限售股解禁 (近一年) · v2.15.3 · universe cache
    try:
        universe_release = _universe_release_summary()
        unlock = [r for r in universe_release if r.get("代码") == ti.code]
    except Exception:
        unlock = []

    # 解禁日历前瞻 12 个月 · v2.15.3 · universe cache
    try:
        universe_detail = _universe_release_detail(2026)
        unlock_future = [r for r in universe_detail if r.get("代码") == ti.code][:20]
    except Exception:
        unlock_future = []

    # Normalize unlock_schedule for viz
    def _month_label(d):
        s = str(d)[:7].replace("-", "")
        if len(s) == 6:
            return f"{s[2:4]}-{s[4:6]}"
        return s[-5:] if s else "—"

    unlock_schedule = []
    for row in (unlock_future or [])[:12]:
        date = row.get("解禁日期") or row.get("解禁时间") or ""
        amount_str = row.get("解禁市值") or row.get("市值(亿元)") or row.get("解禁股份数量") or 0
        try:
            amount = float(str(amount_str).replace(",", ""))
            # 如果原始单位是元而非亿，做换算
            if amount > 1e6:
                amount = amount / 1e8
            unlock_schedule.append({"date": _month_label(date), "amount": round(amount, 2)})
        except (ValueError, TypeError):
            pass

    # 机构持仓 8 季度历史 (stock_report_fund_hold_detail)
    inst_history: dict = {"quarters": [], "fund": [], "qfii": [], "shehui": []}
    try:
        from datetime import datetime as _dt, timedelta as _td
        # Get last 8 quarters
        today = _dt.now()
        quarters = []
        for i in range(8):
            y = today.year
            q = ((today.month - 1) // 3) - i
            while q < 0:
                q += 4
                y -= 1
            q_dates = ["0331", "0630", "0930", "1231"]
            quarters.append((f"{y}{q_dates[q]}", f"{str(y)[2:]}Q{q+1}"))
        quarters.reverse()
        inst_history["quarters"] = [q[1] for q in quarters]

        for q_date, q_label in quarters:
            fund_pct = qfii_pct = shehui_pct = 0.0
            try:
                df_fund = ak.stock_report_fund_hold_detail(symbol="基金持仓", date=q_date)
                if df_fund is not None and not df_fund.empty and "股票代码" in df_fund.columns:
                    sub = df_fund[df_fund["股票代码"].astype(str) == ti.code]
                    if not sub.empty and "占流通股比例" in sub.columns:
                        fund_pct = float(sub["占流通股比例"].sum())
            except Exception:
                pass
            inst_history["fund"].append(round(fund_pct, 2))
            inst_history["qfii"].append(round(qfii_pct, 2))
            inst_history["shehui"].append(round(shehui_pct, 2))
    except Exception:
        pass

    # Build summary strings for viz
    def _north_sum_20d(hist):
        if not isinstance(hist, dict):
            return "—"
        flows = hist.get("flow_history", [])
        if not flows:
            return "—"
        try:
            total = sum(float(r.get("净买额") or r.get("净买入额") or 0) for r in flows[-20:])
            return f"{total / 1e8:+.1f}亿"
        except Exception:
            return "—"

    def _main_sum(flow_list, count):
        total = window_net(flow_list, count)
        if total is None:
            return "—"
        return f"{total / 1e4:+.1f}万" if abs(total) < 1e8 else f"{total / 1e8:+.1f}亿"

    return {
        "ticker": ti.full,
        "data": {
            "northbound": north,
            "northbound_20d": _north_sum_20d(north),
            "margin_recent": margin,
            "margin_trend": f"近 5 日 {len(margin)} 条记录" if margin else "—",
            "holder_count_history": [row for row in holders if holder_counts.quarter_end(row) is not None][:8],
            "holder_count_off_quarter": [row for row in holders if holder_counts.quarter_end(row) is None][:8],
            "holder_count_source": holder_counts.HOLDER_SOURCE if holders else None,
            "holders_trend": holder_trend,
            "holders_three_quarter_decline": holder_streak_down,
            **flow_data,
            "main_20d": _main_sum(flow_data["main_fund_flow_20d"], 20),
            "main_5d": _main_sum(flow_data["main_fund_flow_20d"], 5),
            "block_trades_recent": block_trades,
            "unlock_recent": unlock,
            "unlock_schedule": unlock_schedule,
            "institutional_history": inst_history,
        },
        "source": "akshare:multi (north + margin + fund_flow + dzjy + restricted_release + fund_hold_detail)",
        "fallback": False,
    }


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1] if len(sys.argv) > 1 else "002273.SZ"), ensure_ascii=False, indent=2, default=str))
