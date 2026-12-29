"""wmshare provider · A/HK/US K 线（可选源，opt-in）.

wmshare（赢麻了）是 A股 / 港股 / 美股统一口径数据 SDK：返回前做单位与不变量
校验，量单位为股、额单位为元、涨跌幅为小数。

设计原则：
- **可选依赖**：未安装 wmshare 或取数失败时抛 ProviderError，让链回退到其他源；
  不在模块导入期 import wmshare（保持零 key 默认体验）。
- **opt-in**：默认顺序不变，通过 UZI_PROVIDERS_KLINE=wmshare,akshare 等方式启用。
- **成本纪律**：K 线历史按行计 EC（约 60~75 EC/行），用 begin/end + 估算 n 的
  单次请求，避免锚点分页扫描窗；不要在此做全市场循环。

环境变量（可选）：WMSHARE_CLIENT_ID / WMSHARE_CLIENT_SECRET
未配置时走匿名公共池（可试用，额度共享且限流）。
"""
from __future__ import annotations

import re
from datetime import date, datetime

from . import Provider, register, ProviderError

# UZI K 线链内部中文列名（与 akshare / tushare provider 对齐）
_COLUMNS = ("日期", "开盘", "收盘", "最高", "最低", "成交量", "成交额", "涨跌幅")


def _parse_start(start: str | None) -> date | None:
    if not start:
        return None
    raw = str(start).strip().replace("-", "")
    if len(raw) < 8 or not raw[:8].isdigit():
        return None
    try:
        return datetime.strptime(raw[:8], "%Y%m%d").date()
    except ValueError:
        return None


def _estimate_bars(start: str | None, period: str) -> int:
    """估算从 start 到今天的根数，夹在 [120, 1000]（wmshare 单次上限 1000）."""
    start_dt = _parse_start(start)
    if start_dt is None:
        return 120
    days = max(0, (date.today() - start_dt).days)
    if period == "W":
        est = int(days / 7) + 5
    elif period == "M":
        est = int(days / 30) + 3
    else:
        est = int(days * 242 / 365) + 10
    return max(120, min(1000, est))


def _period_tag(period: str | None) -> tuple[str | None, str]:
    """Return (wmshare freq, normalized period letter)."""
    p = (period or "daily").strip().lower()
    if p in {"weekly", "week", "w"}:
        return "W", "W"
    if p in {"monthly", "month", "m"}:
        return "M", "M"
    return None, "D"


def _adj_tag(adjust: str | None) -> str | None:
    """UZI adjust -> wmshare adj（None=不复权，qfq/hfq 直接透传）."""
    a = (adjust or "").strip().lower()
    if a in {"qfq", "hfq"}:
        return a
    return None  # None / "" / "none" / "nr" / 不复权


def _clean_a_code(code: str) -> str:
    """600519.SH / sh600519 / 600519 -> 600519（wmshare 接受裸码）。"""
    m = re.search(r"(\d{6})", str(code or ""))
    return m.group(1) if m else str(code or "").strip()


def _clean_hk_code(code: str) -> str:
    m = re.search(r"(\d{1,5})", str(code or ""))
    return m.group(1).zfill(5) if m else str(code or "").strip()


def _clean_us_code(code: str) -> str:
    return str(code or "").strip().upper().replace(".US", "")


class _WmshareProvider:
    name = "wmshare"
    requires_key = False
    markets = ("A", "H", "U")

    def __init__(self) -> None:
        self._client = None
        self._import_failed = False

    def _get_client(self):
        if self._client is not None:
            return self._client
        try:
            import wmshare  # type: ignore
        except Exception as exc:  # ImportError or runtime import error
            self._import_failed = True
            raise ProviderError(
                "wmshare 未安装（可选依赖：pip install wmshare；未安装时请使用其他 provider）"
            ) from exc
        try:
            self._client = wmshare.Client.from_env()
        except Exception as exc:
            raise ProviderError(f"wmshare 初始化失败: {exc}") from exc
        return self._client

    def is_available(self) -> bool:
        if self._import_failed:
            return False
        try:
            import wmshare  # type: ignore  # noqa: F401
            return True
        except Exception:
            return False

    def _fetch_kline(
        self,
        code: str,
        period: str,
        start: str,
        adjust: str,
        *,
        market: str,
    ) -> list[dict]:
        cli = self._get_client()
        freq, tag = _period_tag(period)
        n = _estimate_bars(start, tag)
        start_dt = _parse_start(start)
        kwargs: dict = {"symbol": code, "adj": _adj_tag(adjust)}
        if freq is not None:
            kwargs["freq"] = freq
        # wmshare 区间查询要求 begin/end 同时提供；显式 n 时只取区间内最近 n 根。
        if start_dt is not None:
            kwargs["begin"] = start_dt.isoformat()
            kwargs["end"] = date.today().isoformat()
            kwargs["n"] = n
        else:
            kwargs["n"] = 120
        try:
            df = cli.kline.bars(**kwargs)
        except Exception as exc:
            raise ProviderError(f"wmshare.kline.bars({market}): {exc}") from exc
        if df is None or getattr(df, "empty", True):
            raise ProviderError(f"wmshare.kline.bars({market}): empty response for {code}")

        # wmshare 量=股、额=元/本币、percent=小数。
        # A 股与 akshare/tushare provider 对齐：成交量用「手」(1 手=100 股)。
        rows: list[dict] = []
        for rec in df.to_dict("records"):
            vol = rec.get("volume")
            if market == "A" and vol is not None:
                try:
                    vol = float(vol) / 100.0
                except (TypeError, ValueError):
                    vol = None
            pct = rec.get("percent")
            try:
                pct = float(pct) * 100.0 if pct is not None else None
            except (TypeError, ValueError):
                pct = None
            rows.append({
                "日期": str(rec.get("date"))[:10],
                "开盘": rec.get("open"),
                "收盘": rec.get("close"),
                "最高": rec.get("high"),
                "最低": rec.get("low"),
                "成交量": vol,
                "成交额": rec.get("amount"),
                "涨跌幅": pct,
            })
        if not rows:
            raise ProviderError(f"wmshare.kline.bars({market}): no valid rows for {code}")
        return rows

    def fetch_kline_a(self, code: str, period: str = "daily", start: str = "20200101", adjust: str = "qfq") -> list[dict]:
        """A 股日/周/月 K（中文列；成交量单位=手，成交额=元）."""
        return self._fetch_kline(_clean_a_code(code), period, start, adjust, market="A")

    def fetch_kline_hk(self, code: str, period: str = "daily", start: str = "20200101", adjust: str = "qfq") -> list[dict]:
        """港股 K 线（中文列；成交量单位=股，成交额=港元）."""
        return self._fetch_kline(_clean_hk_code(code), period, start, adjust, market="H")

    def fetch_kline_us(self, code: str, period: str = "daily", start: str = "20200101", adjust: str = "qfq") -> list[dict]:
        """美股 K 线（中文列；成交量单位=股，成交额=美元）."""
        return self._fetch_kline(_clean_us_code(code), period, start, adjust, market="U")


register(_WmshareProvider())
