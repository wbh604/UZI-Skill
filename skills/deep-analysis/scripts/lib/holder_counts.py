"""Point-in-time Eastmoney holder observations and strictly quarterly streaks."""
import json
import re
from datetime import date
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HOLDER_SOURCE = "eastmoney:RPT_HOLDERNUM_DET"
_NOTICE = "公告日期"
_PERIOD = "股东户数统计截止日-本次"
_COUNT = "股东户数-本次"
_QUARTER_ENDS = {(3, 31): 0, (6, 30): 1, (9, 30): 2, (12, 31): 3}
_MAX_BYTES = 256 * 1024


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _count(value):
    digits = str(value).strip().replace(",", "")
    if re.fullmatch(r"[0-9]{1,12}", digits) and int(digits) > 0:
        return int(digits)
    return None


def normalize(rows, code, through):
    records = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("SECURITY_CODE") != code:
            continue
        period, notice = _day(row.get("END_DATE")), _day(row.get("HOLD_NOTICE_DATE"))
        if period is None or notice is None or not period <= notice <= through:
            continue
        count = _count(row.get("HOLDER_NUM"))
        old = records.get(period)
        if old is None or old[0] < notice:
            records[period] = (notice, count)
        elif old[0] == notice and old[1] != count:
            records[period] = (notice, None)
    return [
        {"代码": code, _PERIOD: period.isoformat(), _NOTICE: notice.isoformat(), _COUNT: count}
        for period, (notice, count) in sorted(records.items(), reverse=True)
    ]


def fetch(code, through):
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("Invalid A-share code")
    query = urlencode({
        "reportName": "RPT_HOLDERNUM_DET",
        "columns": "SECURITY_CODE,END_DATE,HOLDER_NUM,HOLD_NOTICE_DATE",
        "filter": f'(SECURITY_CODE="{code}")',
        "sortColumns": "END_DATE,HOLD_NOTICE_DATE", "sortTypes": "-1,-1",
        "pageSize": "40", "pageNumber": "1", "source": "WEB", "client": "WEB",
    })
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + query
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=8) as response:
        payload = response.read(_MAX_BYTES + 1)
    if len(payload) > _MAX_BYTES:
        raise ValueError("Eastmoney holder response exceeds size limit")
    obj = json.loads(payload)
    result = obj.get("result") if isinstance(obj, dict) else None
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise ValueError("No Eastmoney holder row list")
    return normalize(rows, code, through)


def quarter_end(row):
    day = _day(row.get(_PERIOD))
    return (day.year * 4 + _QUARTER_ENDS[(day.month, day.day)]
            if day and (day.month, day.day) in _QUARTER_ENDS else None)


def summarize(rows):
    quarters = [(quarter_end(row), row[_COUNT]) for row in rows if quarter_end(row) is not None]
    recent = quarters[:4]
    if (len(recent) < 4 or any(value is None for _, value in recent)
            or any(a[0] - b[0] != 1 for a, b in zip(recent, recent[1:]))):
        return "季报数据不足", None
    changes = [a[1] - b[1] for a, b in zip(recent, recent[1:])]
    if all(delta < 0 for delta in changes):
        return "3 季连降", True
    if all(delta > 0 for delta in changes):
        return "3 季连升", False
    return ("近 3 季持平" if not any(changes) else "近 3 季无连续单向变化"), False
