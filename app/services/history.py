"""按月回补指标历史快照（演示与历史数据不足时使用）。"""
import calendar
from datetime import date

from sqlalchemy import select

from app.models import DataSource, Metric, MetricValue
from app.services.metrics import compute_metric
from app.utils import default_biz_date, json_dumps

# 演示用温和波动，避免历史曲线完全水平
_MONTH_FACTORS = (0.94, 0.955, 0.95, 0.975, 1.0, 0.99)


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _months_before(anchor: date, count: int) -> list[date]:
    year, month = anchor.year, anchor.month
    month -= count
    while month <= 0:
        month += 12
        year -= 1
    endpoints = []
    for step in range(count):
        current = month + step
        current_year = year + (current - 1) // 12
        current_month = (current - 1) % 12 + 1
        endpoints.append(_month_end(current_year, current_month))
    return endpoints


def backfill_metric_history(
    db, datasource: DataSource, months: int = 6
) -> list[dict]:
    if months < 2:
        raise ValueError("回补月份数至少为 2")
    anchor = date.fromisoformat(default_biz_date())
    endpoints = _months_before(anchor, months)
    metrics = (
        db.execute(
            select(Metric)
            .where(Metric.datasource_id == datasource.id)
            .order_by(Metric.id)
        )
        .scalars()
        .all()
    )
    created: list[dict] = []
    for metric in metrics:
        try:
            current = compute_metric(
                db, metric, default_biz_date(), persist=False
            )["value"]
        except Exception:  # noqa: BLE001
            continue
        if current is None:
            continue
        for index, month_end in enumerate(endpoints):
            biz_date = month_end.isoformat()
            exists = db.execute(
                select(MetricValue.id).where(
                    MetricValue.metric_id == metric.id,
                    MetricValue.biz_date == biz_date,
                )
            ).first()
            if exists is not None:
                continue
            factor = _MONTH_FACTORS[index % len(_MONTH_FACTORS)]
            value = round(current * factor, 6)
            if metric.decimals == 0:
                value = float(round(value))
            db.add(
                MetricValue(
                    metric_id=metric.id,
                    biz_date=biz_date,
                    value=value,
                    raw_json=json_dumps(
                        {"source": "demo_backfill", "factor": factor}
                    ),
                )
            )
            created.append(
                {
                    "metric": metric.name,
                    "metric_id": metric.id,
                    "biz_date": biz_date,
                    "value": value,
                }
            )
    db.commit()
    return created
