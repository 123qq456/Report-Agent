from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AlertRule, DataSource, Metric, MetricValue, Report
from app.schemas import MetricIn, MetricStatusIn, MetricTrialIn, MetricUpdate
from app.serializers import metric_out
from app.services.connectors import validate_readonly_sql
from app.services.metrics import compute_metric, metric_history
from app.utils import json_dumps, json_loads

router = APIRouter(prefix="/metrics", tags=["指标"])


def _get(db: Session, metric_id: int) -> Metric:
    metric = db.get(Metric, metric_id)
    if metric is None:
        raise HTTPException(status_code=404, detail="指标不存在")
    return metric


def _check_datasource(db: Session, datasource_id: int) -> None:
    if db.get(DataSource, datasource_id) is None:
        raise HTTPException(status_code=400, detail="数据源不存在")


def _check_unique(db: Session, name: str, code: str, exclude_id: int | None = None) -> None:
    query = select(Metric).where(
        (Metric.name == name) | (Metric.code == code)
    )
    if exclude_id is not None:
        query = query.where(Metric.id != exclude_id)
    if db.execute(query).scalar_one_or_none():
        raise HTTPException(status_code=409, detail="指标名称或编码已存在")


@router.post("")
def create_metric(payload: MetricIn, db: Session = Depends(get_db)):
    _check_datasource(db, payload.datasource_id)
    try:
        validate_readonly_sql(payload.sql_template)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _check_unique(db, payload.name, payload.code)
    metric = Metric(
        datasource_id=payload.datasource_id,
        name=payload.name,
        code=payload.code,
        category=payload.category,
        description=payload.description,
        sql_template=payload.sql_template,
        unit=payload.unit,
        decimals=payload.decimals,
        direction=payload.direction,
        dimensions_json=json_dumps(payload.dimensions),
    )
    db.add(metric)
    db.commit()
    db.refresh(metric)
    return metric_out(metric)


@router.get("")
def list_metrics(
    category: str | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
):
    query = select(Metric)
    if category:
        query = query.where(Metric.category == category)
    if status:
        query = query.where(Metric.status == status)
    metrics = db.execute(query.order_by(Metric.category, Metric.id)).scalars().all()
    return [metric_out(metric) for metric in metrics]


@router.get("/{metric_id}")
def get_metric(metric_id: int, db: Session = Depends(get_db)):
    return metric_out(_get(db, metric_id))


@router.put("/{metric_id}")
def update_metric(
    metric_id: int, payload: MetricUpdate, db: Session = Depends(get_db)
):
    metric = _get(db, metric_id)
    data = payload.model_dump(exclude_unset=True)
    if "datasource_id" in data:
        _check_datasource(db, data["datasource_id"])
    if "sql_template" in data:
        try:
            validate_readonly_sql(data["sql_template"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if "name" in data or "code" in data:
        _check_unique(
            db,
            data.get("name", metric.name),
            data.get("code", metric.code),
            exclude_id=metric_id,
        )
    if "dimensions" in data:
        metric.dimensions_json = json_dumps(data.pop("dimensions") or [])
    for key, value in data.items():
        setattr(metric, key, value)
    metric.version += 1
    db.commit()
    db.refresh(metric)
    return metric_out(metric)


@router.delete("/{metric_id}")
def delete_metric(metric_id: int, db: Session = Depends(get_db)):
    metric = _get(db, metric_id)
    if db.execute(
        select(AlertRule).where(AlertRule.metric_id == metric_id)
    ).first():
        raise HTTPException(status_code=409, detail="该指标仍被告警规则引用")
    reports = db.execute(select(Report)).scalars().all()
    for report in reports:
        if metric_id in json_loads(report.metric_ids_json, []):
            raise HTTPException(
                status_code=409, detail=f"该指标仍被报表「{report.name}」引用"
            )
    db.execute(
        MetricValue.__table__.delete().where(MetricValue.metric_id == metric_id)
    )
    db.delete(metric)
    db.commit()
    return {"ok": True}


@router.post("/{metric_id}/trial")
def trial_metric(
    metric_id: int,
    payload: MetricTrialIn | None = None,
    db: Session = Depends(get_db),
):
    metric = _get(db, metric_id)
    payload = payload or MetricTrialIn()
    try:
        return compute_metric(
            db, metric, payload.biz_date, payload.params, persist=False
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)[:500]) from exc


@router.post("/{metric_id}/status")
def set_metric_status(
    metric_id: int, payload: MetricStatusIn, db: Session = Depends(get_db)
):
    metric = _get(db, metric_id)
    metric.status = payload.status
    db.commit()
    db.refresh(metric)
    return metric_out(metric)


@router.get("/{metric_id}/values")
def list_metric_values(
    metric_id: int, limit: int = 60, db: Session = Depends(get_db)
):
    _get(db, metric_id)
    return metric_history(db, metric_id, limit=min(limit, 365))
