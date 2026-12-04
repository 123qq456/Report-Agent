import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any


def now() -> datetime:
    return datetime.now()


def today() -> date:
    return date.today()


def default_biz_date() -> str:
    return (date.today() - timedelta(days=1)).isoformat()


def valid_date(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value or ""):
        raise ValueError(f"日期格式应为 YYYY-MM-DD：{value}")
    date.fromisoformat(value)
    return value


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def json_loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def extract_scalar(rows: list[list[Any]]) -> float | None:
    if not rows:
        return None
    for value in rows[0]:
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (int, float, Decimal)):
            return float(value)
    return None
