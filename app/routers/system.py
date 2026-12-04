from fastapi import APIRouter, Depends
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    AlertEvent,
    AlertRule,
    AuditLog,
    DataSource,
    Job,
    JobRun,
    Metric,
    NotificationChannel,
    Report,
    ReportSnapshot,
    TableMeta,
)
from app.serializers import event_out, job_run_out
from app.services.scheduler import scheduler

router = APIRouter(prefix="/system", tags=["系统"])


@router.get("/health")
def health(db: Session = Depends(get_db)):
    database_ok = True
    try:
        db.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        database_ok = False
    return {
        "status": "ok" if database_ok else "degraded",
        "version": settings.version,
        "database": database_ok,
        "scheduler_running": scheduler.running,
        "auth_enabled": bool(settings.api_key),
        "llm_enabled": bool(settings.llm_base_url),
    }


def _count(db: Session, model) -> int:
    return db.execute(select(func.count()).select_from(model)).scalar_one()


@router.get("/stats")
def stats(db: Session = Depends(get_db)):
    recent_events = (
        db.execute(
            select(AlertEvent)
            .order_by(AlertEvent.created_at.desc())
            .limit(5)
        )
        .scalars()
        .all()
    )
    rule_ids = {event.rule_id for event in recent_events}
    rules = {
        rule.id: rule.name
        for rule in db.execute(
            select(AlertRule).where(AlertRule.id.in_(rule_ids))
        )
        .scalars()
        .all()
    }
    recent_runs = (
        db.execute(select(JobRun).order_by(JobRun.started_at.desc()).limit(5))
        .scalars()
        .all()
    )
    job_ids = {run.job_id for run in recent_runs}
    jobs = {
        job.id: job.name
        for job in db.execute(select(Job).where(Job.id.in_(job_ids)))
        .scalars()
        .all()
    }
    run_items = []
    for run in recent_runs:
        item = job_run_out(run)
        item["job_name"] = jobs.get(run.job_id, "")
        run_items.append(item)
    return {
        "datasources": _count(db, DataSource),
        "tables": _count(db, TableMeta),
        "metrics": _count(db, Metric),
        "published_metrics": db.execute(
            select(func.count())
            .select_from(Metric)
            .where(Metric.status == "published")
        ).scalar_one(),
        "reports": _count(db, Report),
        "snapshots": _count(db, ReportSnapshot),
        "jobs": _count(db, Job),
        "enabled_jobs": db.execute(
            select(func.count()).select_from(Job).where(Job.enabled.is_(True))
        ).scalar_one(),
        "channels": _count(db, NotificationChannel),
        "firing_events": db.execute(
            select(func.count())
            .select_from(AlertEvent)
            .where(AlertEvent.status.in_(["firing", "acknowledged"]))
        ).scalar_one(),
        "recent_events": [
            event_out(event, rules.get(event.rule_id, ""))
            for event in recent_events
        ],
        "recent_runs": run_items,
    }


@router.get("/audit")
def audit_logs(
    limit: int = 100,
    actor: str | None = None,
    db: Session = Depends(get_db),
):
    query = select(AuditLog)
    if actor:
        query = query.where(AuditLog.actor == actor)
    logs = (
        db.execute(
            query.order_by(AuditLog.created_at.desc()).limit(min(limit, 1000))
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": log.id,
            "actor": log.actor,
            "action": log.action,
            "object_type": log.object_type,
            "status_code": log.status_code,
            "ip": log.ip,
            "created_at": log.created_at.isoformat(),
        }
        for log in logs
    ]
