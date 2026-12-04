"""指标计算与历史值。"""
from sqlalchemy import select

from app.config import settings
from app.models import DataSource, Metric, MetricValue
from app.services.connectors import execute_readonly, render_sql
from app.utils import default_biz_date, extract_scalar, json_dumps, valid_date


def compute_metric(
    db,
    metric: Metric,
    biz_date: str | None = None,
    params: dict | None = None,
    persist: bool = False,
) -> dict:
    biz_date = valid_date(biz_date or default_biz_date())
    datasource = db.get(DataSource, metric.datasource_id)
    if datasource is None or not datasource.enabled:
        raise ValueError("指标未绑定有效的数据源")
    sql = render_sql(metric.sql_template, biz_date, params)
    result = execute_readonly(datasource, sql, settings.max_rows)
    value = extract_scalar(result["rows"])
    if persist:
        db.add(
            MetricValue(
                metric_id=metric.id,
                biz_date=biz_date,
                value=value,
                raw_json=json_dumps(
                    {
                        "columns": result["columns"],
                        "rows": result["rows"][:50],
                    }
                ),
            )
        )
        db.commit()
    return {
        "metric_id": metric.id,
        "name": metric.name,
        "code": metric.code,
        "unit": metric.unit,
        "decimals": metric.decimals,
        "biz_date": biz_date,
        "value": value,
        "columns": result["columns"],
        "rows": result["rows"],
        "truncated": result["truncated"],
        "elapsed_ms": result["elapsed_ms"],
        "sql": result["sql"],
    }


def trend_values(db, metric_id: int, biz_date: str, limit: int = 7) -> list[dict]:
    rows = (
        db.execute(
            select(MetricValue)
            .where(
                MetricValue.metric_id == metric_id,
                MetricValue.biz_date <= biz_date,
            )
            .order_by(MetricValue.created_at.desc())
            .limit(limit * 6)
        )
        .scalars()
        .all()
    )
    latest_by_date: dict[str, float | None] = {}
    for row in rows:
        latest_by_date.setdefault(row.biz_date, row.value)
    dates = sorted(latest_by_date)[-limit:]
    return [{"biz_date": day, "value": latest_by_date[day]} for day in dates]


def metric_history(db, metric_id: int, limit: int = 60) -> list[dict]:
    rows = (
        db.execute(
            select(MetricValue)
            .where(MetricValue.metric_id == metric_id)
            .order_by(MetricValue.created_at.desc())
            .limit(limit * 3)
        )
        .scalars()
        .all()
    )
    latest_by_date: dict[str, dict] = {}
    for row in rows:
        latest_by_date.setdefault(
            row.biz_date,
            {
                "biz_date": row.biz_date,
                "value": row.value,
                "created_at": row.created_at.isoformat(),
            },
        )
    return [latest_by_date[day] for day in sorted(latest_by_date)][-limit:]
