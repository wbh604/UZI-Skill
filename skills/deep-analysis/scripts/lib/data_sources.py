"""Unified data source layer.

Wraps akshare / yfinance / direct HTTP endpoints with caching + retry.
All fetcher scripts in scripts/ should use this module instead of touching libs directly.

Install: pip install akshare yfinance pandas requests
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta
from typing import Any

from .cache import (
    cached,
    TTL_REALTIME,
    TTL_INTRADAY,
    TTL_HOURLY,
    TTL_DAILY,
    TTL_QUARTERLY,
    TTL_STATIC,
)
from .market_router import Market, TickerInfo, parse_ticker
from .kline_quality import clean_kline_rows, configured_kline_order, kline_provider_signature

try:
    import akshare as ak
except ImportError:
    ak = None

try:
    import yfinance as yf
except ImportError:
    yf = None

try:
    import baostock as bs
    _bs_logged_in = False
except ImportError:
    bs = None
    _bs_logged_in = False

try:
    import requests
except ImportError:
    requests = None


# ─────────────────────────────────────────────────────────────
# v2.6 · Tencent qt 通用价格兜底 — 适用于 A/H/U 三市场，简洁稳定
# qt.gtimg.cn 不需 key、无反爬历史，是 push2 挂掉时的可靠备选
# 字段格式：v_{prefix}{code}="type~name~code~current~prev~open~vol~..."
# ─────────────────────────────────────────────────────────────
def _fetch_price_tencent_qt(market: str, code_raw: str) -> dict:
    """Returns {price, change_pct, prev_close, open, high, low, pe_ttm?, pb?, name?}.

    Empty dict on any failure. NEVER raises.
    market: "A" → "sh"/"sz" prefix (decided by code prefix), "H" → "hk", "U" → "us"
    """
    if requests is None:
        return {}
    if market == "A":
        prefix = "sh" if code_raw.startswith(("60", "688", "900")) else "sz"
        symbol = f"{prefix}{code_raw}"
    elif market == "H":
        symbol = f"hk{code_raw.zfill(5)}"
    elif market == "U":
        symbol = f"us{code_raw}"
    else:
        return {}
    url = f"https://qt.gtimg.cn/q={symbol}"
    try:
        r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return {}
        text = r.content.decode("gbk", errors="replace")
        if "=" not in text or '"' not in text:
            return {}
        # Extract content inside quotes
        content = text.split("=", 1)[1].strip().rstrip(";").strip().strip('"')
        parts = content.split("~")
        if len(parts) < 35:
            return {}
        def _f(idx):
            try:
                v = parts[idx].strip()
                return float(v) if v and v != "-" else None
            except (ValueError, IndexError):
                return None
        out = {
            "name": parts[1] if parts[1] else None,
            "price": _f(3),
            "prev_close": _f(4),
            "open": _f(5),
            "change_pct": _f(32),
            "high": _f(33),
            "low": _f(34),
        }
        # PE / PB only present for A-share (and even then only sh prefix)
        if len(parts) > 39:
            pe = _f(39)
            if pe is not None:
                out["pe_ttm"] = pe
        if len(parts) > 44:
            circ_mcap_yi = _f(44)
            if circ_mcap_yi is not None:
                out["circulating_cap"] = f"{circ_mcap_yi}亿"
                out["circulating_cap_raw"] = circ_mcap_yi * 1e8
        if len(parts) > 45:
            total_mcap_yi = _f(45)
            if total_mcap_yi is not None:
                out["market_cap"] = f"{total_mcap_yi}亿"
                out["market_cap_raw"] = total_mcap_yi * 1e8
        if len(parts) > 46:
            pb = _f(46)
            if pb is not None:
                out["pb"] = pb
        return {k: v for k, v in out.items() if v is not None}
    except Exception:
        return {}


def _retry(fn, attempts: int = 3, sleep: float = 0.8):
    last_err = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            last_err = e
            time.sleep(sleep * (i + 1))
    raise last_err


def _append_fallback_snap(out: dict, marker: str) -> None:
    """Append a fallback marker once, preserving existing provenance."""
    current = str(out.get("_fallback_snap") or "")
    parts = [p for p in current.split("+") if p]
    if marker not in parts:
        parts.append(marker)
    out["_fallback_snap"] = "+".join(parts)


def _merge_missing_basic_fields(out: dict, source: dict, marker: str, fields: tuple[str, ...] | None = None) -> bool:
    """Fill only missing basic fields from a fallback source.

    This keeps the existing source priority stable: earlier successful providers
    win, later providers only patch holes. Returns True when at least one field
    was filled so provenance can be audited via _fallback_snap.
    """
    if not source:
        return False
    fields = fields or (
        "name", "price", "change_pct", "open", "prev_close", "high", "low",
        "pe_ttm", "pb", "market_cap", "market_cap_raw",
        "circulating_cap", "circulating_cap_raw", "industry", "listed_date",
    )
    changed = False
    for field in fields:
        if out.get(field) in (None, "", "-") and source.get(field) not in (None, "", "-"):
            out[field] = source[field]
            changed = True
    if changed:
        _append_fallback_snap(out, marker)
    return changed


def _fetch_a_share_name_from_ak_code_name(ti: TickerInfo) -> dict:
    """Return {name} from AkShare's A-share code-name table, or {}."""
    if ak is None:
        return {}
    df = ak.stock_info_a_code_name()
    if df is None or df.empty:
        return {}
    code_col = "code" if "code" in df.columns else ("代码" if "代码" in df.columns else df.columns[0])
    name_col = "name" if "name" in df.columns else ("名称" if "名称" in df.columns else df.columns[1])
    row = df[df[code_col].astype(str).str.zfill(6) == ti.code]
    if row.empty:
        return {}
    name = str(row.iloc[0][name_col]).strip()
    return {"name": name} if name else {}


def _safe_float(value):
    try:
        if value in (None, "", "-"):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _fetch_a_share_basic_from_baostock(ti: TickerInfo, *, include_quote: bool = True) -> dict:
    """Return missing-friendly A-share basic fields from Baostock, or {}.

    Baostock is slower but avoids the Eastmoney/XueQiu HTTP/TLS path. It is used
    as a field-level fallback, not as a replacement for preferred sources.
    """
    from .providers import baostock_provider as _bs_mod
    bs_p = _bs_mod._BaostockProvider()
    if not bs_p.is_available():
        return {}
    bs_p._ensure_login()
    import baostock as _bs
    bs_code = bs_p._bs_code(ti.code)
    source: dict = {}

    if include_quote:
        from datetime import datetime, timedelta
        start_dt = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
        rs = _bs.query_history_k_data_plus(
            bs_code,
            "date,close,peTTM,pbMRQ,psTTM",
            start_date=start_dt,
            frequency="d", adjustflag="2",
        )
        rows = []
        while rs.error_code == "0" and rs.next():
            rows.append(rs.get_row_data())
        if rows:
            last = rows[-1]
            price = _safe_float(last[1])
            pe_ttm = _safe_float(last[2])
            pb = _safe_float(last[3])
            ps_ttm = _safe_float(last[4])
            if price is not None:
                source["price"] = price
            if pe_ttm is not None:
                source["pe_ttm"] = round(pe_ttm, 2)
            if pb is not None:
                source["pb"] = round(pb, 2)
            if ps_ttm is not None:
                source["ps_ttm"] = round(ps_ttm, 2)

    rs2 = _bs.query_stock_basic(code=bs_code)
    info = []
    while rs2.error_code == "0" and rs2.next():
        info.append(rs2.get_row_data())
    if info:
        if len(info[0]) > 1 and info[0][1]:
            source["name"] = info[0][1]
        if len(info[0]) > 2 and info[0][2]:
            source["listed_date"] = info[0][2]
    return source


def _parse_em_direct_payload(data: dict) -> dict:
    """Normalize EastMoney push2 single-stock payload.

    push2 fields use mixed scales:
    - f43/f60: price * 100
    - f170: change pct * 100
    - f47: volume in lots, never a fallback for change pct
    - f116/f117: market cap / circulating cap in yuan
    """
    if not data:
        return {}

    def _scaled(field: str, scale: float = 100.0):
        raw = data.get(field)
        return raw / scale if raw not in (None, "", "-") else None

    out: dict[str, Any] = {}
    price = _scaled("f43")
    prev_close = _scaled("f60")
    change_pct = _scaled("f170")
    if change_pct is None and price and prev_close:
        change_pct = round((price - prev_close) / prev_close * 100, 2)

    if price:
        out["price"] = price
    if prev_close:
        out["prev_close"] = prev_close
    if change_pct is not None:
        out["change_pct"] = round(change_pct, 2)
    if data.get("f47") not in (None, "", "-"):
        out["volume"] = data.get("f47")
    if data.get("f162"):
        out["pe_ttm"] = data["f162"] / 100
    if data.get("f167"):
        out["pb"] = data["f167"] / 100
    if data.get("f116"):
        out["market_cap"] = f"{round(data['f116'] / 1e8, 1)}亿"
        out["market_cap_raw"] = data["f116"]
    if data.get("f117"):
        out["circulating_cap"] = f"{round(data['f117'] / 1e8, 1)}亿"
        out["circulating_cap_raw"] = data["f117"]
    return out


def _ensure_a_share_basic_fields(out: dict, ti: TickerInfo) -> dict:
    """Field-level fallback gate for A-share basic data.

    Earlier fetchers may partially succeed (for example, price/PE/PB but no
    name). This gate patches only missing report-critical fields after the normal
    chain has run, preserving all already populated values.
    """
    critical_fields = ("name", "price", "pe_ttm", "pb", "market_cap", "industry", "listed_date")

    def _missing_any(fields: tuple[str, ...]) -> bool:
        return any(out.get(f) in (None, "", "-") for f in fields)

    if not _missing_any(critical_fields):
        return out

    try:
        qt = _fetch_price_tencent_qt("A", ti.code)
        _merge_missing_basic_fields(out, qt, "field:tencent_qt", fields=(
            "name", "price", "change_pct", "open", "prev_close", "high", "low",
            "pe_ttm", "pb", "market_cap", "market_cap_raw", "circulating_cap", "circulating_cap_raw",
        ))
    except Exception as e:
        out["_field_tencent_err"] = f"{type(e).__name__}: {str(e)[:80]}"

    if _missing_any(("name", "price", "pe_ttm", "pb", "listed_date")):
        try:
            bs_source = _fetch_a_share_basic_from_baostock(ti, include_quote=_missing_any(("price", "pe_ttm", "pb")))
            _merge_missing_basic_fields(out, bs_source, "field:baostock", fields=(
                "name", "price", "pe_ttm", "pb", "listed_date",
            ))
            if out.get("ps_ttm") in (None, "", "-") and bs_source.get("ps_ttm") not in (None, "", "-"):
                out["ps_ttm"] = bs_source["ps_ttm"]
        except Exception as e:
            out["_field_baostock_err"] = f"{type(e).__name__}: {str(e)[:80]}"

    if out.get("name") in (None, "", "-"):
        try:
            _merge_missing_basic_fields(out, _fetch_a_share_name_from_ak_code_name(ti), "field:ak_code_name", fields=("name",))
        except Exception as e:
            out["_field_ak_code_name_err"] = f"{type(e).__name__}: {str(e)[:80]}"

    if out.get("industry") in (None, "", "-"):
        industry = _known_stock_industry(ti.code)
        if industry:
            out["industry"] = industry
            _append_fallback_snap(out, "field:known_industry")

    return out


# ─────────────────────────────────────────────────────────────
# 0. Basic info (name, industry, price, mcap, PE, PB)
# ─────────────────────────────────────────────────────────────
def fetch_basic(ti: TickerInfo) -> dict:
    """Returns a dict with: code, name, industry, price, change_pct, market_cap, pe_ttm, pb.

    TTL = 60s (real-time quote). Use STOCK_NO_CACHE=1 to bypass entirely.
    """
    if ti.market == "A":
        return cached(ti.full, f"basic__{ti.code}", lambda: _fetch_basic_a(ti), ttl=TTL_REALTIME)
    if ti.market == "H":
        return cached(ti.full, f"basic__{ti.code}", lambda: _fetch_basic_hk(ti), ttl=TTL_REALTIME)
    return cached(ti.full, f"basic__{ti.code}", lambda: _fetch_basic_us(ti), ttl=TTL_REALTIME)


def _fetch_basic_a(ti: TickerInfo) -> dict:
    if ak is None:
        raise RuntimeError("akshare not installed")
    out = {"code": ti.full}
    xq_symbol = ("SH" if ti.full.endswith("SH") else "SZ") + ti.code

    # TIER 0 (optional): MX 妙想 Skills Hub — official NLP API. Used when MX_APIKEY is set.
    # Much more stable than scraping push2.eastmoney.com in Mainland networks.
    if _mx_available():
        try:
            from .mx_api import MXClient
            client = MXClient()
            snap = client.fetch_snapshot(ti.code)
            if snap:
                # MX returns human-readable keys like "最新价", "总市值", "PE(TTM)"
                # Normalize into our schema where possible; ignore what we can't map.
                def _mx_num(*labels):
                    for lb in labels:
                        v = snap.get(lb)
                        if v is None or v == "" or v == "-":
                            continue
                        try:
                            return float(v)
                        except (ValueError, TypeError):
                            continue
                    return None

                price = _mx_num("最新价", "收盘价", "当前价")
                if price:
                    out.update({
                        "name": out.get("name") or (snap.get("_mx_entity") or "").split("(")[0].strip() or None,
                        "price": price,
                        "pe_ttm": _mx_num("市盈率(TTM)", "PE(TTM)", "PE"),
                        "pb": _mx_num("市净率", "PB"),
                        "market_cap_raw": _mx_num("总市值", "市值"),
                        "industry": out.get("industry") or snap.get("所属行业") or snap.get("申万行业") or None,
                    })
                    mcap_raw = out.get("market_cap_raw")
                    if mcap_raw:
                        out["market_cap"] = f"{round(mcap_raw / 1e8, 1)}亿"
                    out["_fallback_snap"] = "mx-snapshot"
        except Exception as e:
            out["_mx_err"] = f"{type(e).__name__}: {str(e)[:120]}"

    # PRIMARY: stock_individual_basic_info_xq (XueQiu backend, bypasses eastmoney push2)
    # Aggressive retry: 4 attempts with 2s base delay because XueQiu SSL sometimes flakes
    try:
        df = _retry(lambda: ak.stock_individual_basic_info_xq(symbol=xq_symbol), attempts=4, sleep=2.0)
        if df is not None and not df.empty:
            info = dict(zip(df["item"], df["value"]))
            industry_field = info.get("affiliate_industry")
            industry_name = None
            if isinstance(industry_field, dict):
                industry_name = industry_field.get("ind_name")
            out.update({
                "name": info.get("org_short_name_cn") or info.get("name"),
                "full_name": info.get("org_name_cn"),
                "name_en": info.get("org_short_name_en"),
                "industry": industry_name,
                "main_business": info.get("main_operation_business"),
                "intro": info.get("org_cn_introduction"),
                "staff_num": info.get("staff_num"),
                "legal_rep": info.get("legal_representative"),
                "chairman": info.get("chairman"),
                "actual_controller": info.get("actual_controller"),
                "reg_asset": info.get("reg_asset"),
                "listed_date": info.get("listed_date"),
                "website": info.get("org_website"),
                "office_address": info.get("office_address_cn"),
                "province": info.get("provincial_name"),
            })
    except Exception as e:
        out["_xq_basic_err"] = str(e)

    # PRIMARY: stock_individual_spot_xq (XueQiu realtime quote, bypasses push2)
    try:
        df = _retry(lambda: ak.stock_individual_spot_xq(symbol=xq_symbol), attempts=4, sleep=2.0)
        if df is not None and not df.empty:
            info = dict(zip(df["item"], df["value"]))

            def _getf(*keys):
                for k in keys:
                    v = info.get(k)
                    if v is not None and v != "":
                        try:
                            return float(v)
                        except (ValueError, TypeError):
                            pass
                return None

            price = _getf("现价")
            mcap = _getf("资产净值/总市值")  # XueQiu's weird key name for total 市值
            circ = _getf("流通值")

            out.update({
                "price": price or out.get("price"),
                "change_pct": _getf("涨幅"),  # real intraday pct change
                "open": _getf("今开"),
                "prev_close": _getf("昨收"),
                "high": _getf("最高"),
                "low": _getf("最低"),
                "high_52w": _getf("52周最高"),
                "low_52w": _getf("52周最低"),
                "volume": _getf("成交量"),
                "turnover": _getf("成交额"),
                "turnover_rate": _getf("周转率"),  # XueQiu calls 换手率 → 周转率
                "market_cap": f"{round(mcap/1e8, 1)}亿" if mcap else out.get("market_cap"),
                "market_cap_raw": mcap,
                "circulating_cap": f"{round(circ/1e8, 1)}亿" if circ else out.get("circulating_cap"),
                "circulating_cap_raw": circ,
                "pe_ttm": _getf("市盈率(TTM)"),
                "pe_static": _getf("市盈率(静)"),
                "pe_dynamic": _getf("市盈率(动)"),
                "pb": _getf("市净率"),
                "eps": _getf("每股收益"),
                "bps": _getf("每股净资产"),
                "dividend_yield_ttm": _getf("股息率(TTM)"),
                "ytd_return_pct": _getf("今年以来涨幅"),
                "amplitude": _getf("振幅"),
                "total_shares": _getf("基金份额/总股本"),
                "float_shares": _getf("流通股"),
                "listed_date": str(info.get("发行日期", "")),
            })
            out["_fallback_snap"] = "xueqiu-spot"
            return _ensure_a_share_basic_fields(out, ti)
    except Exception as e:
        out["_xq_spot_err"] = str(e)

    # FALLBACK 1: old stock_individual_info_em (push2 — usually blocked)
    try:
        df = _retry(lambda: ak.stock_individual_info_em(symbol=ti.code), attempts=2)
        info = dict(zip(df["item"], df["value"]))
        out.update({
            "name": out.get("name") or info.get("股票简称"),
            "industry": out.get("industry") or info.get("行业"),
            "market_cap": out.get("market_cap") or info.get("总市值"),
            "circulating_cap": out.get("circulating_cap") or info.get("流通市值"),
            "list_date": out.get("list_date") or info.get("上市时间"),
        })
    except Exception as e:
        out["_info_err"] = str(e)

    # FALLBACK 2: stock_zh_a_spot_em (push2 bulk — usually blocked)
    try:
        snap = _retry(lambda: ak.stock_zh_a_spot_em(), attempts=2)
        row = snap[snap["代码"] == ti.code]
        if not row.empty and not out.get("price"):
            out.update({
                "price": float(row["最新价"].iloc[0]),
                "change_pct": float(row["涨跌幅"].iloc[0]),
                "pe_ttm": float(row["市盈率-动态"].iloc[0]) if row["市盈率-动态"].iloc[0] not in ("", "-", None) else out.get("pe_ttm"),
                "pb": float(row["市净率"].iloc[0]) if row["市净率"].iloc[0] not in ("", "-", None) else out.get("pb"),
            })
            return _ensure_a_share_basic_fields(out, ti)
    except Exception as e:
        out["_snap_err"] = str(e)

    def _needs_pe_or_mcap() -> bool:
        return not out.get("pe_ttm") or not out.get("market_cap")

    # Fallback 1: direct push2 HTTP for single ticker (bypass spot_em bulk)
    if requests and (not out.get("price") or _needs_pe_or_mcap()):
        try:
            secid = f"1.{ti.code}" if ti.full.endswith("SH") else f"0.{ti.code}"
            url = "https://push2.eastmoney.com/api/qt/stock/get"
            params = {
                "secid": secid,
                "fields": "f43,f44,f45,f46,f47,f48,f50,f57,f58,f60,f116,f117,f162,f164,f167,f170",
                "ut": "fa5fd1943c7b386f172d6893dbfba10b",
            }
            r = requests.get(url, params=params, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            data = (r.json() or {}).get("data") or {}
            if data:
                parsed = _parse_em_direct_payload(data)
                out.update({k: v for k, v in parsed.items() if v not in (None, "", "-")})
                out["_fallback_snap"] = "em-direct"
        except Exception as e:
            out["_em_direct_err"] = str(e)

    # Fallback 2: 腾讯 qt.gtimg.cn (完全独立的 host, 不走 eastmoney)
    # Always try if we're missing PE/PB/market_cap, even if price is set
    if requests and (not out.get("price") or _needs_pe_or_mcap()):
        try:
            prefix = "sh" if ti.full.endswith("SH") else "sz"
            url = f"http://qt.gtimg.cn/q={prefix}{ti.code}"
            r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            # Response: v_sz002273="51~水晶光电~002273~29.93~29.18~29.20~...";
            text = r.text
            if "~" in text:
                start = text.find('"') + 1
                end = text.rfind('"')
                payload = text[start:end]
                parts = payload.split("~")
                if len(parts) > 45:
                    name = parts[1]
                    try:
                        price = float(parts[3]) if parts[3] else 0
                        prev_close = float(parts[4]) if parts[4] else 0
                        chg_pct = ((price - prev_close) / prev_close * 100) if prev_close else 0
                    except (ValueError, IndexError):
                        price = prev_close = chg_pct = 0
                    try:
                        total_mcap_yi = float(parts[45]) if len(parts) > 45 and parts[45] else 0
                    except (ValueError, IndexError):
                        total_mcap_yi = 0
                    try:
                        circ_mcap_yi = float(parts[44]) if len(parts) > 44 and parts[44] else 0
                    except (ValueError, IndexError):
                        circ_mcap_yi = 0
                    try:
                        pe_ttm = float(parts[39]) if len(parts) > 39 and parts[39] else None
                    except (ValueError, IndexError):
                        pe_ttm = None
                    try:
                        pb_val = float(parts[46]) if len(parts) > 46 and parts[46] else None
                    except (ValueError, IndexError):
                        pb_val = None
                    # Accumulate, don't overwrite existing populated fields
                    if not out.get("name"):
                        out["name"] = name
                    if not out.get("price") and price:
                        out["price"] = price
                        out["change_pct"] = round(chg_pct, 2)
                    if not out.get("pe_ttm") and pe_ttm:
                        out["pe_ttm"] = pe_ttm
                    if not out.get("pb") and pb_val:
                        out["pb"] = pb_val
                    if not out.get("market_cap") and total_mcap_yi:
                        out["market_cap"] = f"{total_mcap_yi}亿"
                        out["market_cap_raw"] = total_mcap_yi * 1e8
                    if not out.get("circulating_cap") and circ_mcap_yi:
                        out["circulating_cap"] = f"{circ_mcap_yi}亿"
                    out["_fallback_snap"] = out.get("_fallback_snap") or "tencent-qt"
        except Exception as e:
            out["_tencent_err"] = str(e)

    # Fallback 3: 新浪 hq.sinajs.cn (另一个完全独立的 host)
    if requests and not out.get("price"):
        try:
            prefix = "sh" if ti.full.endswith("SH") else "sz"
            url = f"http://hq.sinajs.cn/list={prefix}{ti.code}"
            r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
            text = r.text
            start = text.find('"') + 1
            end = text.rfind('"')
            payload = text[start:end]
            parts = payload.split(",")
            if len(parts) > 30:
                name = parts[0]
                open_p = float(parts[1]) if parts[1] else 0
                prev_close = float(parts[2]) if parts[2] else 0
                price = float(parts[3]) if parts[3] else 0
                chg_pct = ((price - prev_close) / prev_close * 100) if prev_close else 0
                out.update({
                    "name": out.get("name") or name,
                    "price": price,
                    "change_pct": round(chg_pct, 2),
                })
                out["_fallback_snap"] = "sina-hq"
        except Exception as e:
            out["_sina_err"] = str(e)

    # LAST RESORT 1: industry lookup from known map (critical for downstream fetchers)
    # This covers the case where ALL realtime APIs failed but we still need to know
    # the industry to make industry/materials/futures fetchers work.
    if not out.get("industry"):
        out["industry"] = _known_stock_industry(ti.code)

    # LAST RESORT 2: PE/PB from baidu gushitong (works when xueqiu/tencent/eastmoney all blocked)
    if not out.get("pe_ttm"):
        try:
            df_pe = ak.stock_zh_valuation_baidu(symbol=ti.code, indicator="市盈率(TTM)", period="近一年")
            if df_pe is not None and not df_pe.empty and "value" in df_pe.columns:
                # 取最新一个非空值（含负值）· 不能跳负取正 —— 亏损股会被显示成历史正 PE，
                # 是最危险的估值误导（负 PE 看起来"很便宜"）
                for v in reversed(df_pe["value"].tolist()):
                    if v is not None and str(v).strip() not in ("", "nan", "--"):
                        out["pe_ttm"] = round(float(v), 3)
                        out["_baidu_pe_fallback"] = "历史序列最新值 · 非实时 TTM"
                        break
        except Exception as e:
            out["_baidu_pe_err"] = str(e)[:80]

    if not out.get("pb"):
        try:
            df_pb = ak.stock_zh_valuation_baidu(symbol=ti.code, indicator="市净率", period="近一年")
            if df_pb is not None and not df_pb.empty and "value" in df_pb.columns:
                for v in reversed(df_pb["value"].tolist()):
                    if v and float(v) > 0:
                        out["pb"] = round(float(v), 3)
                        break
        except Exception as e:
            out["_baidu_pb_err"] = str(e)[:80]

    # LAST RESORT 3: market cap from baidu 总市值 (baidu returns in 亿 directly)
    if not out.get("market_cap"):
        try:
            df_mc = ak.stock_zh_valuation_baidu(symbol=ti.code, indicator="总市值", period="近一年")
            if df_mc is not None and not df_mc.empty and "value" in df_mc.columns:
                for v in reversed(df_mc["value"].tolist()):
                    if v and float(v) > 0:
                        mc = float(v)
                        # Baidu 返回已经是亿为单位
                        out["market_cap"] = f"{round(mc, 1)}亿"
                        out["market_cap_raw"] = mc * 1e8
                        break
        except Exception as e:
            out["_baidu_mcap_err"] = str(e)[:80]

    # v2.6 · FINAL FALLBACK · Tencent qt — XueQiu/push2/baidu 全挂时的兜底
    # 不需 key、无反爬、稳定，特别适合 Codex/海外环境
    if not out.get("price"):
        qt = _fetch_price_tencent_qt("A", ti.code)
        if qt.get("price"):
            out["price"] = qt["price"]
            out["change_pct"] = out.get("change_pct") or qt.get("change_pct")
            out["open"] = out.get("open") or qt.get("open")
            out["prev_close"] = out.get("prev_close") or qt.get("prev_close")
            out["high"] = out.get("high") or qt.get("high")
            out["low"] = out.get("low") or qt.get("low")
            out["pe_ttm"] = out.get("pe_ttm") or qt.get("pe_ttm")
            out["pb"] = out.get("pb") or qt.get("pb")
            out["name"] = out.get("name") or qt.get("name")
            _append_fallback_snap(out, "tencent_qt")

    # v3.4.2 · Windows + Clash + Schannel TLS 兜底 · baostock 完全绕过 SSL 兼容性问题
    # 群友反馈：东方财富 Schannel TLS 不兼容 / 即使走 DIRECT 也还是 Schannel ·
    # 但 baostock 走自有协议 · 完全不受影响 · 是 Windows Clash 用户的关键 fallback.
    # 拉数据：close → price · peTTM → pe_ttm · pbMRQ → pb · code_name → name
    if not out.get("pe_ttm") or not out.get("pb"):
        try:
            from .providers import baostock_provider as _bs_mod
            bs_p = _bs_mod._BaostockProvider()
            if bs_p.is_available():
                bs_p._ensure_login()
                bs_code = bs_p._bs_code(ti.code)
                from datetime import datetime, timedelta
                # 取最近 10 个交易日 · 拿最后一条
                start_dt = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
                rs = bs_p.__class__._BS_MODULE_REF if False else None  # placeholder
                import baostock as _bs
                rs = _bs.query_history_k_data_plus(
                    bs_code,
                    "date,close,peTTM,pbMRQ,psTTM",
                    start_date=start_dt,
                    frequency="d", adjustflag="2",
                )
                rows = []
                while rs.error_code == "0" and rs.next():
                    rows.append(rs.get_row_data())
                if rows:
                    last = rows[-1]
                    out["price"] = out.get("price") or float(last[1])
                    out["pe_ttm"] = out.get("pe_ttm") or (round(float(last[2]), 2) if last[2] not in (None, "") else None)
                    out["pb"] = out.get("pb") or (round(float(last[3]), 2) if last[3] not in (None, "") else None)
                    if last[4] not in (None, ""):
                        out["ps_ttm"] = out.get("ps_ttm") or round(float(last[4]), 2)
                    # 拉股票名（如果之前都没拿到）
                    if not out.get("name"):
                        rs2 = _bs.query_stock_basic(code=bs_code)
                        info = []
                        while rs2.error_code == "0" and rs2.next():
                            info.append(rs2.get_row_data())
                        if info:
                            out["name"] = info[0][1]
                            out["listed_date"] = out.get("listed_date") or info[0][2]
                    out["_fallback_snap"] = (out.get("_fallback_snap", "") + "+baostock").lstrip("+")
        except Exception as e:
            out["_baostock_err"] = f"{type(e).__name__}: {str(e)[:80]}"

    _ensure_a_share_basic_fields(out, ti)
    return out


# Hardcoded industry map for common A-share stocks (used as last-resort fallback
# when all realtime APIs fail). Updated periodically from 申万/中证 classifications.
_STOCK_INDUSTRY_MAP: dict[str, str] = {
    # 光学光电子
    "002273": "光学光电子", "002281": "光学光电子", "300433": "光学光电子",
    "688127": "光学光电子", "002456": "光学光电子", "603501": "光学光电子",
    # 白酒
    "600519": "白酒", "000858": "白酒", "000568": "白酒", "002304": "白酒",
    "600809": "白酒", "600779": "白酒", "000799": "白酒",
    # 半导体
    "688981": "半导体", "603986": "半导体", "002371": "半导体", "002129": "半导体",
    "300782": "半导体", "688012": "半导体", "688008": "半导体", "688536": "半导体",
    # 新能源 / 电池
    "300750": "电池", "002594": "汽车整车", "300014": "电池", "002460": "电池",
    "300207": "电池", "300124": "电池", "300919": "电池",
    # AI / 算力
    "300308": "光模块", "300394": "光模块", "300502": "光模块", "002463": "光模块",
    # 医药生物
    "300760": "医药生物", "600276": "医药生物", "603259": "医药生物", "600196": "医药生物",
    # 消费电子
    "002475": "消费电子", "002241": "消费电子", "002938": "消费电子",
    # 银行
    "601398": "银行", "601939": "银行", "601288": "银行", "600036": "银行",
    "601166": "银行", "000001": "银行",
    # 保险
    "601318": "保险", "601601": "保险", "601628": "保险", "601336": "保险",
    # 证券
    "600030": "证券", "601688": "证券", "000776": "证券",
    # 房地产
    "000002": "房地产", "600048": "房地产", "001979": "房地产",
    # 钢铁
    "600019": "钢铁", "600808": "钢铁", "000898": "钢铁",
    # 家电
    "000333": "家电", "000651": "家电", "600690": "家电",
    # 食品饮料
    "600887": "食品饮料", "603288": "食品饮料",
    # 港口
    "000582": "港口", "601018": "港口", "600017": "港口", "600018": "港口",
    "000905": "港口", "601298": "港口", "000507": "港口",
    # 交通运输
    "601006": "交通运输", "600009": "交通运输", "601111": "交通运输",
    # 航运
    "601866": "航运", "601872": "航运", "600026": "航运", "601880": "航运",
    # 建筑
    "601668": "建筑装饰", "601186": "建筑装饰", "002051": "建筑装饰",
    # 电力
    "600900": "电力", "601985": "电力", "600886": "电力",
    # 煤炭
    "601088": "煤炭", "600188": "煤炭", "601898": "煤炭",
    # 军工
    "600893": "军工", "000768": "军工", "601989": "军工",
    # 汽车
    "600104": "汽车", "601238": "汽车", "000625": "汽车",
}


def _known_stock_industry(code: str) -> str | None:
    return _STOCK_INDUSTRY_MAP.get(code)


def _fetch_basic_hk(ti: TickerInfo) -> dict:
    """v2.5 · HK basic info via multi-source fallback chain.

    Old version only called ak.stock_hk_spot_em() which goes through push2
    (blocked in 2026). Now we layer:
      1. hk_data_sources.fetch_hk_basic_combined  (XQ + EM company profile + EM valuation)
      2. ak.stock_hk_spot_em (legacy push2 path; kept for price/change_pct if reachable)
      3. MX妙想 API (if MX_APIKEY set; covers HK too)
    """
    if ak is None:
        raise RuntimeError("akshare not installed")

    code5 = ti.code.zfill(5)
    out: dict[str, Any] = {"code": ti.full}

    # PRIMARY: multi-source enrichment (industry/PE/PB/mcap/ranks/profile)
    try:
        from .hk_data_sources import fetch_hk_basic_combined
        enriched = fetch_hk_basic_combined(code5)
        # Merge non-private fields
        for k, v in enriched.items():
            if k.startswith("_") or k in ("code5",):
                continue
            if v is not None and v != "":
                out[k] = v
        if "_ranks" in enriched:
            out["_ranks"] = enriched["_ranks"]
        out["_fallback_snap"] = "hk_combined(xq+em_profile+em_valuation)"
    except Exception as e:
        out["_hk_combined_err"] = f"{type(e).__name__}: {str(e)[:120]}"

    # SECONDARY: legacy push2 spot for fresh price/change_pct (often blocked, but try)
    try:
        df = _retry(lambda: ak.stock_hk_spot_em(), attempts=2, sleep=1.0)
        row = df[df["代码"] == code5]
        if not row.empty:
            r = row.iloc[0]
            try: out["price"] = float(r.get("最新价", 0)) or out.get("price")
            except (ValueError, TypeError): pass
            try: out["change_pct"] = float(r.get("涨跌幅", 0))
            except (ValueError, TypeError): pass
            if not out.get("market_cap"):
                out["market_cap"] = r.get("总市值")
            if not out.get("name"):
                out["name"] = r.get("名称")
    except Exception as e:
        out["_em_spot_err"] = f"{type(e).__name__}: {str(e)[:120]}"

    # TERTIARY: MX 妙想 API (if available — also covers HK)
    if _mx_available() and not out.get("price"):
        try:
            from .mx_api import MXClient
            client = MXClient()
            snap = client.fetch_snapshot(code5)
            if snap:
                price = None
                for k in ("最新价", "收盘价", "现价"):
                    v = snap.get(k)
                    if v not in (None, "", "-"):
                        try:
                            price = float(v); break
                        except (ValueError, TypeError):
                            continue
                if price:
                    out["price"] = price
                out["_fallback_snap"] = (out.get("_fallback_snap", "") + "+mx").lstrip("+")
        except Exception as e:
            out["_mx_err"] = f"{type(e).__name__}: {str(e)[:120]}"

    # v2.6 · QUATERNARY · Tencent qt 兜底（HK price 在前 3 层都缺时常发生）
    if not out.get("price"):
        qt = _fetch_price_tencent_qt("H", code5)
        if qt.get("name") and not out.get("name"):
            out["name"] = qt["name"]
        if qt.get("price"):
            out["price"] = qt["price"]
            out["change_pct"] = out.get("change_pct") or qt.get("change_pct")
            out["open"] = out.get("open") or qt.get("open")
            out["prev_close"] = out.get("prev_close") or qt.get("prev_close")
            out["high"] = out.get("high") or qt.get("high")
            out["low"] = out.get("low") or qt.get("low")
            out["_fallback_snap"] = (out.get("_fallback_snap", "") + "+tencent_qt").lstrip("+")

    return out


def _fetch_basic_us(ti: TickerInfo) -> dict:
    if yf is None:
        raise RuntimeError("yfinance not installed")
    from .global_peers import to_yahoo_symbol
    t = yf.Ticker(to_yahoo_symbol(ti))
    info = _retry(lambda: t.info)
    return {
        "code": ti.full,
        "name": info.get("longName") or info.get("shortName"),
        "industry": info.get("industry"),
        "market_cap": info.get("marketCap"),
        "price": info.get("currentPrice") or info.get("regularMarketPrice"),
        "change_pct": info.get("regularMarketChangePercent"),
        "pe_ttm": info.get("trailingPE"),
        "pb": info.get("priceToBook"),
    }


# ─────────────────────────────────────────────────────────────
# 1. K-line (OHLCV)
# ─────────────────────────────────────────────────────────────
def fetch_kline(ti: TickerInfo, period: str = "daily", start: str = "20240101", adjust: str = "qfq") -> list[dict]:
    """K-line OHLCV. TTL = 5min during day, naturally serves stale-OK after close."""
    key = f"kline__{ti.code}__{period}__{start}__{adjust}"
    configured = kline_provider_signature() if ti.market in ("A", "H", "U") else ""
    if configured:
        key += "__providers_v1__" + configured
    rows = cached(ti.full, key, lambda: _checked_kline(
        _fetch_kline_impl(ti, period, start, adjust)), ttl=TTL_INTRADAY)
    if configured and not (isinstance(rows, list) and rows and isinstance(rows[0], dict)
                           and rows[0].get("_kline_fetch_error")):
        from .providers import ProviderError
        from .providers.kline_contract import request_parameters, validate_rows
        try:
            _, begin, end, _ = request_parameters(period, start, adjust, ti.market)
            return validate_rows(rows, begin, end)
        except ProviderError as exc:
            return [{"_kline_fetch_error": str(exc)}]
    return _checked_kline(rows)


def _checked_kline(rows) -> list[dict]:
    clean = clean_kline_rows(rows)
    if clean:
        return clean
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("_kline_fetch_error"):
                return [{"_kline_fetch_error": str(row["_kline_fetch_error"])}]
    return [{"_kline_fetch_error": "No complete and valid OHLC bars from data sources"}]


def _fetch_kline_impl(ti: TickerInfo, period: str, start: str, adjust: str) -> list[dict]:
    """K-line with multi-source fallback chain.

    A-share fallback order:
      1. akshare.stock_zh_a_hist  (东财, primary)
      2. akshare.stock_zh_a_daily (新浪, secondary)
      3. baostock                  (官方接口)
      4. 东财直连 push2his HTTP    (no lib)
      5. 新浪直连 quotes HTTP      (no lib)
      6. 腾讯直连 ifzq HTTP        (no lib)
    """
    if ti.market in ("A", "H", "U") and configured_kline_order():
        return _kline_configured_chain(ti, period, start, adjust)
    if ti.market == "A":
        return _kline_a_share_chain(ti, period, start, adjust)
    if ti.market == "H":
        return _kline_hk_chain(ti, period, start, adjust)
    return _kline_us_chain(ti)


def _kline_configured_chain(ti: TickerInfo, period: str, start: str, adjust: str) -> list[dict]:
    """Only explicit opt-in changes the normal entry point.

    Append compatible built-in adapters after configured providers; old legacy
    paths that silently substitute daily/unadjusted history are not safe here.
    """
    from .providers import ProviderError, try_chain
    from .providers.kline_contract import request_parameters, validate_rows
    method = {"A": "fetch_kline_a", "H": "fetch_kline_hk", "U": "fetch_kline_us"}[ti.market]
    try:
        period, begin, end, adjust = request_parameters(period, start, adjust, ti.market)
        rows, source = try_chain(
            method, "kline", ti.market, code=ti.full, period=period,
            start=begin.strftime("%Y%m%d"), adjust=adjust,
            validate=lambda data: validate_rows(data, begin, end),
            append_fallbacks=("akshare", "baostock", "tushare"),
        )
        return [{**row, "_kline_source": source} for row in rows]
    except ProviderError as exc:
        return [{"_kline_fetch_error": str(exc)}]


def _kline_a_share_chain(ti: TickerInfo, period: str, start: str, adjust: str) -> list[dict]:
    code = ti.code
    errors: list[str] = []

    # ── 1. akshare 东财
    if ak:
        try:
            provider = getattr(ak, "stock_zh_a_hist_em", None) or getattr(ak, "stock_zh_a_hist")
            df = _retry(lambda: provider(symbol=code, period=period, start_date=start, adjust=adjust), attempts=2)
            if df is not None and len(df) > 0:
                rows = clean_kline_rows(df.to_dict("records"))
                if rows:
                    return rows
        except Exception as e:
            errors.append(f"akshare-em: {e}")

    # ── 2. akshare 新浪
    if ak:
        try:
            sina_symbol = ("sh" if ti.full.endswith("SH") else "sz") + code
            provider = getattr(ak, "stock_zh_a_hist_sina", None)
            if provider:
                df = _retry(lambda: provider(symbol=sina_symbol, period=period, start_date=start, adjust=adjust), attempts=2)
            elif period == "daily":
                df = _retry(lambda: ak.stock_zh_a_daily(symbol=sina_symbol, start_date=start, adjust=adjust), attempts=2)
            else:
                df = None
            if df is not None and len(df) > 0:
                # Normalize column names to match em format (中文)
                rename = {"date": "日期", "open": "开盘", "close": "收盘", "high": "最高", "low": "最低", "volume": "成交量", "amount": "成交额"}
                df = df.rename(columns=rename)
                rows = clean_kline_rows(df.to_dict("records"))
                if rows:
                    return rows
        except Exception as e:
            errors.append(f"akshare-sina: {e}")

    # ── 3. baostock
    if bs:
        try:
            global _bs_logged_in
            if not _bs_logged_in:
                bs.login()
                _bs_logged_in = True
            bs_code = ("sh." if ti.full.endswith("SH") else "sz.") + code
            rs = bs.query_history_k_data_plus(
                bs_code,
                "date,open,high,low,close,volume,amount,turn,pctChg",
                start_date=f"{start[:4]}-{start[4:6]}-{start[6:8]}",
                frequency="d",
                adjustflag="2" if adjust == "qfq" else "3",
            )
            rows = []
            while rs.error_code == "0" and rs.next():
                row = rs.get_row_data()
                rows.append({
                    "日期": row[0], "开盘": float(row[1] or 0), "最高": float(row[2] or 0),
                    "最低": float(row[3] or 0), "收盘": float(row[4] or 0),
                    "成交量": float(row[5] or 0), "成交额": float(row[6] or 0),
                    "换手率": float(row[7] or 0), "涨跌幅": float(row[8] or 0),
                })
            rows = clean_kline_rows(rows)
            if rows:
                return rows
        except Exception as e:
            errors.append(f"baostock: {e}")

    # ── 4. 东财直连 HTTP
    if requests:
        try:
            secid = f"1.{code}" if ti.full.endswith("SH") else f"0.{code}"
            url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            params = {
                "secid": secid, "ut": "fa5fd1943c7b386f172d6893dbfba10b",
                "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "klt": "101", "fqt": "1" if adjust == "qfq" else "0", "lmt": "500",
            }
            r = requests.get(url, params=params, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            data = r.json().get("data") or {}
            klines = data.get("klines") or []
            rows = []
            for line in klines:
                parts = line.split(",")
                if len(parts) >= 7:
                    rows.append({
                        "日期": parts[0], "开盘": float(parts[1]), "收盘": float(parts[2]),
                        "最高": float(parts[3]), "最低": float(parts[4]),
                        "成交量": float(parts[5]), "成交额": float(parts[6]),
                    })
            rows = clean_kline_rows(rows)
            if rows:
                return rows
        except Exception as e:
            errors.append(f"em-direct: {e}")

    # ── 5. 新浪直连 HTTP
    if requests:
        try:
            sina_sym = ("sh" if ti.full.endswith("SH") else "sz") + code
            url = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
            params = {"symbol": sina_sym, "scale": "240", "ma": "no", "datalen": "500"}
            r = requests.get(url, params=params, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            data = r.json() if r.text and r.text != "null" else []
            rows = []
            for d in data:
                rows.append({
                    "日期": d.get("day"), "开盘": float(d.get("open", 0)), "最高": float(d.get("high", 0)),
                    "最低": float(d.get("low", 0)), "收盘": float(d.get("close", 0)),
                    "成交量": float(d.get("volume", 0)),
                })
            rows = clean_kline_rows(rows)
            if rows:
                return rows
        except Exception as e:
            errors.append(f"sina-direct: {e}")

    # ── 6. 腾讯直连 HTTP
    if requests:
        try:
            tx_sym = ("sh" if ti.full.endswith("SH") else "sz") + code
            url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
            params = {"param": f"{tx_sym},day,,,500,qfq"}
            r = requests.get(url, params=params, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            payload = r.json().get("data", {}).get(tx_sym, {})
            klines = payload.get("qfqday") or payload.get("day") or []
            rows = []
            for line in klines:
                if len(line) >= 6:
                    rows.append({
                        "日期": line[0], "开盘": float(line[1]), "收盘": float(line[2]),
                        "最高": float(line[3]), "最低": float(line[4]), "成交量": float(line[5]),
                    })
            rows = clean_kline_rows(rows)
            if rows:
                return rows
        except Exception as e:
            errors.append(f"tencent-direct: {e}")

    # ── 7. v2.10.6 · providers chain (tushare / efinance) 作为最末层兜底
    # 只在前 6 层都失败后跑：tushare 需要 TUSHARE_TOKEN，efinance 需要 pip
    try:
        from lib.providers import try_chain, ProviderError as _PE
        try:
            def valid_bars(data):
                rows = clean_kline_rows(data)
                if not rows:
                    raise _PE("no valid OHLC bars")
                return rows
            rows, src = try_chain(
                "fetch_kline_a", dim="kline", market="A",
                code=code, period=period, start=start, adjust=adjust, validate=valid_bars,
            )
            rows = clean_kline_rows(rows)
            if rows:
                print(f"    [kline] 所有默认源失败，providers/{src} 救场 ({len(rows)} 根)")
                return rows
        except _PE as e:
            errors.append(f"providers: {e}")
    except ImportError:
        pass

    # ── All failed
    return [{"_kline_fetch_error": "; ".join(errors) or "no source available"}]


def _kline_hk_chain(ti: TickerInfo, period: str, start: str, adjust: str) -> list[dict]:
    """v2.7.2 · HK K-line multi-source fallback chain.

    之前只有 ak.stock_hk_hist 一条路径（东财 push2his），GFW/代理丢包时直接 0 根。
    补齐 3 条后备：
      1. ak.stock_hk_hist_em    (东财; 兼容旧 stock_hk_hist)
      2. ak.stock_hk_hist_sina  (新浪; 日线兼容旧 stock_hk_daily)
      3. yfinance 0700.HK       (海外镜像, 补最后兜底)
    """
    code5 = ti.code.zfill(5)
    errors: list[str] = []

    # ── 1. akshare 东财
    if ak:
        try:
            provider = getattr(ak, "stock_hk_hist_em", None) or getattr(ak, "stock_hk_hist")
            df = _retry(lambda: provider(symbol=code5, period=period, start_date=start, adjust=adjust), attempts=2)
            if df is not None and len(df) > 0:
                rows = clean_kline_rows(df.to_dict("records"))
                if rows:
                    return rows
                errors.append("akshare-hk-em: no valid bars")
        except Exception as e:
            errors.append(f"akshare-hk-em: {type(e).__name__}: {str(e)[:80]}")

    # ── 2. akshare 新浪
    if ak:
        try:
            provider = getattr(ak, "stock_hk_hist_sina", None)
            if provider:
                df = _retry(lambda: provider(symbol=code5, period=period, adjust=adjust), attempts=2)
            elif period == "daily":
                df = _retry(lambda: ak.stock_hk_daily(symbol=code5, adjust=adjust), attempts=2)
            else:
                df = None
            if df is not None and len(df) > 0:
                # Sina 返回 date/open/high/low/close/volume/amount，归一到东财中文列
                if start:
                    try:
                        import pandas as _pd
                        df["date"] = _pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
                        df = df[df["date"] >= f"{start[:4]}-{start[4:6]}-{start[6:8]}"]
                    except Exception:
                        pass
                rename = {"date": "日期", "open": "开盘", "close": "收盘", "high": "最高", "low": "最低", "volume": "成交量", "amount": "成交额"}
                df = df.rename(columns=rename)
                rows = clean_kline_rows(df.to_dict("records"))
                if rows:
                    return rows
                errors.append("akshare-hk-sina: no valid bars")
        except Exception as e:
            errors.append(f"akshare-hk-sina: {type(e).__name__}: {str(e)[:80]}")

    # ── 3. yfinance
    if yf:
        try:
            yf_code = f"{code5.lstrip('0') or '0'}.HK"  # 0700 → 700.HK, 09988 → 9988.HK
            t = yf.Ticker(yf_code)
            start_date = f"{start[:4]}-{start[4:6]}-{start[6:8]}" if start and len(start) == 8 else "2024-01-01"
            df = _retry(lambda: t.history(start=start_date, interval="1d"), attempts=2)
            if df is not None and len(df) > 0:
                df = df.reset_index()
                # 归一列名到中文
                rename = {"Date": "日期", "Open": "开盘", "Close": "收盘", "High": "最高", "Low": "最低", "Volume": "成交量"}
                df = df.rename(columns=rename)
                rows = clean_kline_rows(df.to_dict("records"))
                if rows:
                    return rows
                errors.append("yfinance-hk: no valid bars")
        except Exception as e:
            errors.append(f"yfinance-hk: {type(e).__name__}: {str(e)[:80]}")

    # ── 4. v2.13.7 · Yahoo Chart v8 HTTP fallback（Grok 验证源 · 零 Key）
    try:
        yf_code = f"{code5.lstrip('0') or '0'}.HK"
        rows = clean_kline_rows(_yahoo_v8_chart(yf_code, range_="2y"))
        if rows:
            return rows
    except Exception as e:
        errors.append(f"yahoo-v8-hk: {type(e).__name__}: {str(e)[:80]}")

    return [{"_kline_fetch_error": "; ".join(errors) or "no HK source available"}]


def _yahoo_v8_chart(symbol: str, range_: str = "2y") -> list[dict]:
    """v2.13.7 · Yahoo Chart v8 HTTP fallback · Grok 清单验证 · 零 Key.

    URL: query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range={range}
    返回东财中文列格式（日期/开盘/收盘/最高/最低/成交量）· 与 akshare 对齐.
    symbol 例：AAPL / 0700.HK / 9988.HK.
    """
    if not requests:
        return []
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range={range_}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json,text/plain,*/*",
        "Referer": "https://finance.yahoo.com/",
    }
    # 429 时 retry 一次（Yahoo 常见瞬时限流）
    try:
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code == 429:
            import time as _time
            _time.sleep(2)
            r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return []
        data = r.json()
        result = (data.get("chart") or {}).get("result") or []
        if not result:
            return []
        res0 = result[0]
        ts_arr = res0.get("timestamp") or []
        q = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
        opens = q.get("open") or []
        closes = q.get("close") or []
        highs = q.get("high") or []
        lows = q.get("low") or []
        vols = q.get("volume") or []
        from datetime import datetime as _dt
        rows: list[dict] = []
        for i, ts in enumerate(ts_arr):
            if i >= len(closes) or closes[i] is None:
                continue
            rows.append({
                "日期": _dt.fromtimestamp(ts).strftime("%Y-%m-%d"),
                "开盘": opens[i] if i < len(opens) else None,
                "收盘": closes[i],
                "最高": highs[i] if i < len(highs) else None,
                "最低": lows[i] if i < len(lows) else None,
                "成交量": vols[i] if i < len(vols) else None,
            })
        return rows
    except Exception:
        return []


def _kline_us_chain(ti: TickerInfo) -> list[dict]:
    """US K-line: yfinance → akshare → yahoo v8 → stooq HTTP fallback."""
    from .global_peers import to_yahoo_symbol
    symbol = to_yahoo_symbol(ti)
    if yf:
        try:
            t = yf.Ticker(symbol)
            df = _retry(lambda: t.history(period="2y", interval="1d"), attempts=2)
            if df is not None and len(df) > 0:
                df = df.reset_index()
                rows = clean_kline_rows(df.to_dict("records"))
                if rows:
                    return rows
        except Exception:
            pass
    if ak:
        try:
            df = ak.stock_us_hist(symbol=symbol, period="daily", start_date="20240101", adjust="qfq")
            if df is not None and len(df) > 0:
                rows = clean_kline_rows(df.to_dict("records"))
                if rows:
                    return rows
        except Exception:
            pass
    # v2.13.7 · Yahoo Chart v8 HTTP（绕开 yfinance cookie/crumb 机制，更稳）
    rows = clean_kline_rows(_yahoo_v8_chart(symbol, range_="2y"))
    if rows:
        return rows
    if requests:
        try:
            url = f"https://stooq.com/q/d/l/?s={symbol.lower()}.us&i=d"
            r = requests.get(url, timeout=12)
            lines = r.text.strip().splitlines()
            if len(lines) > 1:
                rows = []
                for line in lines[1:]:
                    parts = line.split(",")
                    if len(parts) >= 6:
                        rows.append({
                            "Date": parts[0], "Open": float(parts[1]), "High": float(parts[2]),
                            "Low": float(parts[3]), "Close": float(parts[4]), "Volume": float(parts[5]),
                        })
                return rows
        except Exception:
            pass
    return []


# ─────────────────────────────────────────────────────────────
# 2. Financials (3 statements)
# ─────────────────────────────────────────────────────────────
def fetch_financials(ti: TickerInfo) -> dict:
    """Quarterly financials. TTL = 24h (季报频率)."""
    return cached(ti.full, f"fin__{ti.code}", lambda: _fetch_financials_impl(ti), ttl=TTL_QUARTERLY)


def _fetch_financials_impl(ti: TickerInfo) -> dict:
    if ti.market == "A" and ak:
        try:
            abstract = ak.stock_financial_abstract(symbol=ti.code)
            indicator = ak.stock_financial_analysis_indicator(symbol=ti.code)
            return {
                "abstract": abstract.head(20).to_dict("records") if abstract is not None else [],
                "indicator": indicator.head(20).to_dict("records") if indicator is not None else [],
            }
        except Exception as e:
            return {"error": str(e)}
    if ti.market == "U" and yf:
        t = yf.Ticker(ti.code)
        return {
            "income": t.financials.to_dict() if t.financials is not None else {},
            "quarterly_income": t.quarterly_financials.to_dict() if t.quarterly_financials is not None else {},
            "balance": t.balance_sheet.to_dict() if t.balance_sheet is not None else {},
            "cashflow": t.cashflow.to_dict() if t.cashflow is not None else {},
        }
    return {}


# ─────────────────────────────────────────────────────────────
# 3. 龙虎榜 (A only)
# ─────────────────────────────────────────────────────────────
def fetch_lhb_recent(ti: TickerInfo, days: int = 30) -> list[dict]:
    """LHB updates daily after market close. TTL = 2h (cover the window after close)."""
    if ti.market != "A" or ak is None:
        return []
    key = f"lhb__{ti.code}__{days}"
    return cached(ti.full, key, lambda: _fetch_lhb_impl(ti, days), ttl=TTL_DAILY)


def fetch_lhb_evidence(ti: TickerInfo, days: int = 30) -> dict:
    """Versioned evidence: failed queries are never a verified zero."""
    if ti.market != "A":
        return {"status": "not_applicable", "verified": False, "records": [], "board_dates": [], "errors": []}
    if ak is None:
        return {"status": "error", "verified": False, "records": [], "board_dates": [], "errors": ["akshare unavailable"]}
    return cached(ti.full, f"lhb_evidence_v2__{ti.code}__{days}",
                  lambda: _fetch_lhb_evidence_impl(ti, days), ttl=TTL_DAILY)


def _fetch_lhb_impl(ti: TickerInfo, days: int) -> list[dict]:
    # Legacy list API; consumers needing absence evidence must use fetch_lhb_evidence.
    return _fetch_lhb_evidence_impl(ti, days)["records"]


def _fetch_lhb_evidence_impl(ti: TickerInfo, days: int) -> dict:
    """Fetch seat-level LHB records for the past N days.

    akshare 1.18+ broke the ``date="近一月"/"近三月"`` shortcuts on
    ``stock_lhb_stock_detail_em`` (returns ``None`` → silent empty result).
    We now enumerate the stock's actual on-board dates via
    ``stock_lhb_stock_detail_date_em`` and iterate each date with the
    ``YYYYMMDD`` format that the API still accepts.

    The ``交易营业部名称`` column is renamed to ``营业部名称`` so the
    downstream consumers (``fetch_lhb.py::split_inst_vs_youzi`` and
    ``lib/seat_db.py::match_seats_in_lhb``) keep working unchanged.
    """
    result = {"records": [], "status": "error", "verified": False,
              "board_dates": [], "failed_dates": [], "errors": [],
              "source": "akshare:stock_lhb_stock_detail_date_em + stock_lhb_stock_detail_em",
              "fetched_at": datetime.now().isoformat()}
    try:
        dates_df = ak.stock_lhb_stock_detail_date_em(symbol=ti.code)
    except Exception as exc:
        result["errors"].append(f"dates: {type(exc).__name__}: {exc}")
        return result
    if dates_df is None or "交易日" not in dates_df.columns:
        result["errors"].append("dates response missing 交易日 schema")
        return result

    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    dates: list[str] = []
    for d in dates_df["交易日"].astype(str):
        d10 = d[:10]  # "2026-04-17" or "2026-04-17 00:00:00" → take first 10
        if d10 >= cutoff:
            dates.append(d10.replace("-", ""))

    dates = sorted(set(dates))
    result["board_dates"] = dates
    all_records: list[dict] = []
    for dt in dates:
        try:
            df = ak.stock_lhb_stock_detail_em(symbol=ti.code, date=dt)
        except Exception as exc:
            result["failed_dates"].append(dt)
            result["errors"].append(f"{dt}: {type(exc).__name__}: {exc}")
            continue
        if df is None or df.empty:
            result["failed_dates"].append(dt)
            result["errors"].append(f"{dt}: empty seat response for known board date")
            continue
        # Normalize seat column name for downstream consumers
        for legacy in ("交易营业部名称", "交易营业部"):
            if legacy in df.columns and "营业部名称" not in df.columns:
                df = df.rename(columns={legacy: "营业部名称"})
                break
        df["上榜日"] = dt
        all_records.extend(df.to_dict("records"))
    result["records"] = all_records
    result["verified"] = not result["failed_dates"]
    result["status"] = ("partial" if all_records else "error") if result["failed_dates"] else ("ok" if dates else "no_records")
    return result


# ─────────────────────────────────────────────────────────────
# 4. News / Telegraph (财联社)
# ─────────────────────────────────────────────────────────────
def fetch_news(ti: TickerInfo, limit: int = 30) -> list[dict]:
    """News TTL = 1h (hot news shouldn't be stale)."""
    if ak is None:
        return []
    key = f"news__{ti.code}__{limit}"
    return cached(ti.full, key, lambda: _fetch_news_impl(ti, limit), ttl=TTL_HOURLY)


def _fetch_news_impl(ti: TickerInfo, limit: int) -> list[dict]:
    try:
        if ti.market == "A":
            df = ak.stock_news_em(symbol=ti.code)
            return df.head(limit).to_dict("records") if df is not None else []
    except Exception:
        return []
    return []


# ─────────────────────────────────────────────────────────────
# 5. Sentiment / hot rank
# ─────────────────────────────────────────────────────────────
def fetch_hot_rank(ti: TickerInfo) -> dict:
    """Sentiment hot rank. TTL = 5min (changes intraday)."""
    if ak is None or ti.market != "A":
        return {}
    key = f"hot__{ti.code}"
    return cached(ti.full, key, lambda: _fetch_hot_impl(ti), ttl=TTL_INTRADAY)


def _fetch_hot_impl(ti: TickerInfo) -> dict:
    try:
        df = ak.stock_hot_rank_detail_em(symbol=ti.code)
        return {"rank_history": df.head(30).to_dict("records") if df is not None else []}
    except Exception:
        return {}


# ─────────────────────────────────────────────────────────────
# 6. North-bound capital (A only)
# ─────────────────────────────────────────────────────────────
def fetch_northbound(ti: TickerInfo) -> dict:
    """North-bound capital. TTL = 2h (daily aggregate)."""
    if requests is None or ti.market != "A":
        return {}
    key = f"hsgt__{ti.code}"
    return cached(ti.full, key, lambda: _fetch_north_impl(ti), ttl=TTL_DAILY)


def _fetch_north_impl(ti: TickerInfo) -> dict:
    """Fetch the newest northbound records with one bounded HTTP request.

    AkShare's helper follows every page even though the API sorts newest first.
    Some long-listed stocks have hundreds of pages, which exceeds the pipeline
    timeout and makes resume retry forever. The fixed EastMoney host and strict
    six-digit code validation also keep user input out of the URL authority.
    """
    if requests is None or not re.fullmatch(r"\d{6}", ti.code):
        return {}
    try:
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        params = {
            "sortColumns": "TRADE_DATE",
            "sortTypes": "-1",
            "pageSize": "500",
            "pageNumber": "1",
            "reportName": "RPT_MUTUAL_HOLDSTOCKNDATE_STA",
            "columns": "ALL",
            "source": "WEB",
            "client": "WEB",
            "filter": f'(SECURITY_CODE="{ti.code}")(INTERVAL_TYPE="1")',
        }
        response = requests.get(
            url,
            params=params,
            timeout=12,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": f"https://data.eastmoney.com/hsgt/StockHdStatistics/{ti.code}.html",
            },
        )
        response.raise_for_status()
        result = (response.json() or {}).get("result") or {}
        rows = result.get("data") or []
        latest_rows = sorted(
            (row for row in rows if isinstance(row, dict)),
            key=lambda row: str(row.get("TRADE_DATE") or ""),
        )[-60:]

        def _num_or_none(value):
            try:
                return float(value) if value not in (None, "") else None
            except (TypeError, ValueError):
                return None

        return {
            "flow_history": [
                {
                    "持股日期": str(row.get("TRADE_DATE") or "")[:10],
                    "当日收盘价": _num_or_none(row.get("CLOSE_PRICE")),
                    "当日涨跌幅": _num_or_none(row.get("CHANGE_RATE")),
                    "持股数量": _num_or_none(row.get("HOLD_SHARES")),
                    "持股市值": _num_or_none(row.get("HOLD_MARKET_CAP")),
                    "持股数量占A股百分比": _num_or_none(row.get("HOLD_SHARES_RATIO")),
                    "今日增持股数": _num_or_none(row.get("ADD_SHARES_REPAIR")),
                    "今日增持资金": _num_or_none(row.get("PREDICT_AMC")),
                    "今日持股市值变化": _num_or_none(row.get("HMC_CHANGE")),
                }
                for row in latest_rows
            ]
        }
    except Exception:
        return {}


# ─────────────────────────────────────────────────────────────
# 7. Research reports
# ─────────────────────────────────────────────────────────────
def fetch_research_reports(ti: TickerInfo) -> list[dict]:
    """Research reports. TTL = 24h (mostly stable)."""
    if ak is None or ti.market != "A":
        return []
    key = f"research__{ti.code}"
    return cached(ti.full, key, lambda: _fetch_research_impl(ti), ttl=TTL_QUARTERLY)


def _fetch_research_impl(ti: TickerInfo) -> list[dict]:
    try:
        df = ak.stock_research_report_em(symbol=ti.code)
        return df.head(20).to_dict("records") if df is not None else []
    except Exception:
        return []


# ─────────────────────────────────────────────────────────────
# Top-level: resolve Chinese name → ticker
# ─────────────────────────────────────────────────────────────
# Is MX (东方财富妙想) API available? Checked at import time for quick gating.
def _mx_available() -> bool:
    """Checked at call-time so callers can set MX_APIKEY after import (e.g. from .env)."""
    return bool(os.environ.get("MX_APIKEY"))


# Back-compat constant (some callers may reference it).
MX_AVAILABLE = _mx_available()


def resolve_chinese_name_rich(name: str) -> dict:
    """Resolve a Chinese stock name with full candidate info for user-facing suggestions.

    Returns:
        {"resolved":    TickerInfo | None,   # set only on confident match
         "candidates":  list[dict],           # up to 5 candidates for UI disambiguation
         "source":      "mx"|"exact"|"fuzzy"|"none",
         "user_input":  name}

    Match order (most accurate first):
        1. MX 妙想 API — official NLP, handles character-order typos ("北部港湾"→"北部湾港")
        2. akshare exact substring (preserves legacy behaviour for valid names)
        3. local Levenshtein fuzzy match against the full A-share name index

    Callers that need the legacy `TickerInfo | None` signature should use
    `resolve_chinese_name()` (thin wrapper).
    """
    user_input = name

    # Tier 1: MX API
    if _mx_available():
        try:
            from .mx_api import MXClient
            client = MXClient()
            hits = client.resolve_entity(name)
            if hits:
                h = hits[0]
                ti = parse_ticker(h["secuCode"])
                cands = [
                    {"code": x["secuCode"], "name": x["fullName"],
                     "distance": 0, "source": "mx"}
                    for x in hits[:5]
                ]
                return {"resolved": ti, "candidates": cands,
                        "source": "mx", "user_input": user_input}
        except Exception:
            pass

    # Tier 2: akshare exact substring (legacy)
    if ak is not None:
        for fetch in (
            lambda: ak.stock_zh_a_spot_em(),
            lambda: ak.stock_info_a_code_name(),
        ):
            try:
                df = fetch()
                if df is None or df.empty:
                    continue
                name_col = "名称" if "名称" in df.columns else ("name" if "name" in df.columns else df.columns[1])
                code_col = "代码" if "代码" in df.columns else ("code" if "code" in df.columns else df.columns[0])
                row = df[df[name_col].astype(str).str.contains(name, na=False)]
                if not row.empty:
                    code = str(row.iloc[0][code_col])
                    matched_name = str(row.iloc[0][name_col])
                    ti = parse_ticker(code)
                    return {"resolved": ti,
                            "candidates": [{"code": ti.full, "name": matched_name,
                                            "distance": 0, "source": "exact"}],
                            "source": "exact", "user_input": user_input}
            except Exception:
                continue

    # Tier 3: local fuzzy match
    try:
        from .name_matcher import fuzzy_match
        hits = fuzzy_match(name, top_k=5, max_distance=2)
    except Exception:
        hits = []
    if hits:
        cands = [
            {"code": parse_ticker(h["code"]).full, "name": h["name"],
             "distance": h["distance"], "source": "fuzzy"}
            for h in hits
        ]
        # Only auto-resolve if a single dominant candidate (distance 0, or uniquely closer)
        auto = None
        if hits[0]["distance"] == 0:
            auto = parse_ticker(hits[0]["code"])
        return {"resolved": auto, "candidates": cands,
                "source": "fuzzy", "user_input": user_input}

    return {"resolved": None, "candidates": [],
            "source": "none", "user_input": user_input}


def resolve_chinese_name(name: str) -> TickerInfo | None:
    """Legacy shim. Returns TickerInfo only when we are confident (MX/exact/fuzzy-d=0).

    For ambiguous matches, callers should use `resolve_chinese_name_rich()` to
    see the candidate list and ask the user.
    """
    r = resolve_chinese_name_rich(name)
    return r["resolved"]


if __name__ == "__main__":
    import json
    ti = parse_ticker("002273")
    print(json.dumps(fetch_basic(ti), ensure_ascii=False, indent=2, default=str))
