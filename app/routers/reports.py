from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Job, Metric, Report, ReportSnapshot
from app.schemas import GenerateIn, ReportIn, ReportUpdate
from app.serializers import report_out, snapshot_out
from app.services.reports import (
    generate_snapshot,
    latest_snapshot,
    snapshot_to_excel,
)
from app.utils import json_dumps

router = APIRouter(prefix="/reports", tags=["报表"])


def _get(db: Session, report_id: int) -> Report:
    report = db.get(Report, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="报表不存在")
    return report


def _check_metrics(db: Session, metric_ids: list[int]) -> None:
    if not metric_ids:
        return
    found = set(
        db.execute(select(Metric.id).where(Metric.id.in_(metric_ids)))
        .scalars()
        .all()
    )
    missing = [metric_id for metric_id in metric_ids if metric_id not in found]
    if missing:
        raise HTTPException(
            status_code=400, detail=f"指标不存在：{missing}"
        )


@router.post("")
def create_report(payload: ReportIn, db: Session = Depends(get_db)):
    _check_metrics(db, payload.metric_ids)
    duplicate = db.execute(
        select(Report).where(Report.name == payload.name)
    ).scalar_one_or_none()
    if duplicate:
        raise HTTPException(status_code=409, detail="报表名称已存在")
    report = Report(
        name=payload.name,
        description=payload.description,
        metric_ids_json=json_dumps(payload.metric_ids),
        layout=payload.layout,
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return report_out(report)


@router.get("")
def list_reports(db: Session = Depends(get_db)):
    reports = db.execute(select(Report).order_by(Report.id)).scalars().all()
    result = []
    for report in reports:
        data = report_out(report)
        latest = latest_snapshot(db, report.id)
        data["latest_snapshot"] = (
            {
                "id": latest.id,
                "biz_date": latest.biz_date,
                "created_at": latest.created_at.isoformat(),
            }
            if latest
            else None
        )
        result.append(data)
    return result


@router.get("/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    snapshot = db.get(ReportSnapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="快照不存在")
    return snapshot_out(snapshot, with_payload=True)


@router.get("/snapshots/{snapshot_id}/excel")
def export_snapshot_excel(snapshot_id: int, db: Session = Depends(get_db)):
    snapshot = db.get(ReportSnapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="快照不存在")
    content = snapshot_to_excel(snapshot)
    filename = f"report_{snapshot.report_id}_{snapshot.biz_date}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"
        },
    )


@router.get("/{report_id}")
def get_report(report_id: int, db: Session = Depends(get_db)):
    return report_out(_get(db, report_id))


@router.put("/{report_id}")
def update_report(
    report_id: int, payload: ReportUpdate, db: Session = Depends(get_db)
):
    report = _get(db, report_id)
    data = payload.model_dump(exclude_unset=True)
    if "metric_ids" in data:
        _check_metrics(db, data["metric_ids"])
        report.metric_ids_json = json_dumps(data.pop("metric_ids"))
    if "name" in data:
        duplicate = db.execute(
            select(Report).where(
                Report.name == data["name"], Report.id != report_id
            )
        ).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="报表名称已存在")
    for key, value in data.items():
        setattr(report, key, value)
    db.commit()
    db.refresh(report)
    return report_out(report)


@router.delete("/{report_id}")
def delete_report(report_id: int, db: Session = Depends(get_db)):
    report = _get(db, report_id)
    job = db.execute(
        select(Job).where(Job.type == "report", Job.target_id == report_id)
    ).first()
    if job:
        raise HTTPException(status_code=409, detail="该报表仍被定时任务引用")
    db.execute(
        ReportSnapshot.__table__.delete().where(
            ReportSnapshot.report_id == report_id
        )
    )
    db.delete(report)
    db.commit()
    return {"ok": True}


@router.post("/{report_id}/generate")
def generate(
    report_id: int,
    payload: GenerateIn | None = None,
    db: Session = Depends(get_db),
):
    report = _get(db, report_id)
    payload = payload or GenerateIn()
    try:
        snapshot = generate_snapshot(db, report, payload.biz_date)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)[:500]) from exc
    return snapshot_out(snapshot, with_payload=True)


@router.get("/{report_id}/snapshots")
def list_snapshots(
    report_id: int, limit: int = 20, db: Session = Depends(get_db)
):
    _get(db, report_id)
    snapshots = (
        db.execute(
            select(ReportSnapshot)
            .where(ReportSnapshot.report_id == report_id)
            .order_by(ReportSnapshot.created_at.desc())
            .limit(min(limit, 200))
        )
        .scalars()
        .all()
    )
    return [snapshot_out(snapshot) for snapshot in snapshots]
