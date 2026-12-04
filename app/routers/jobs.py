from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import DataSource, Job, JobRun, Report
from app.schemas import JobIn, JobUpdate
from app.serializers import job_out, job_run_out
from app.services.scheduler import reload_jobs, run_job_now, validate_cron

router = APIRouter(prefix="/jobs", tags=["定时任务"])


def _get(db: Session, job_id: int) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


def _validate(db: Session, job_type: str, target_id: int | None) -> None:
    if job_type == "report":
        if not target_id:
            raise HTTPException(status_code=400, detail="报表任务必须指定 target_id")
        if db.get(Report, target_id) is None:
            raise HTTPException(status_code=400, detail="目标报表不存在")
    elif job_type == "metadata_sync":
        if not target_id:
            raise HTTPException(status_code=400, detail="同步任务必须指定数据源 target_id")
        if db.get(DataSource, target_id) is None:
            raise HTTPException(status_code=400, detail="目标数据源不存在")


def _check_cron(cron: str) -> None:
    try:
        validate_cron(cron)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=400, detail=f"Cron 表达式无效：{exc}"
        ) from exc


def _reschedule(db: Session, job_id: int) -> None:
    try:
        reload_jobs(db)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=500, detail=f"任务已保存，但调度注册失败：{exc}"
        ) from exc


@router.post("")
def create_job(payload: JobIn, db: Session = Depends(get_db)):
    _check_cron(payload.cron)
    _validate(db, payload.type, payload.target_id)
    duplicate = db.execute(
        select(Job).where(Job.name == payload.name)
    ).scalar_one_or_none()
    if duplicate:
        raise HTTPException(status_code=409, detail="任务名称已存在")
    job = Job(
        name=payload.name,
        type=payload.type,
        cron=payload.cron,
        target_id=payload.target_id,
        enabled=payload.enabled,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    _reschedule(db, job.id)
    return job_out(job)


@router.get("")
def list_jobs(db: Session = Depends(get_db)):
    jobs = db.execute(select(Job).order_by(Job.id)).scalars().all()
    return [job_out(job) for job in jobs]


@router.get("/{job_id}/runs")
def list_runs(job_id: int, limit: int = 20, db: Session = Depends(get_db)):
    _get(db, job_id)
    runs = (
        db.execute(
            select(JobRun)
            .where(JobRun.job_id == job_id)
            .order_by(JobRun.started_at.desc())
            .limit(min(limit, 200))
        )
        .scalars()
        .all()
    )
    return [job_run_out(run) for run in runs]


@router.put("/{job_id}")
def update_job(job_id: int, payload: JobUpdate, db: Session = Depends(get_db)):
    job = _get(db, job_id)
    data = payload.model_dump(exclude_unset=True)
    if "cron" in data:
        _check_cron(data["cron"])
    effective_type = data.get("type", job.type)
    effective_target = data.get("target_id", job.target_id)
    _validate(db, effective_type, effective_target)
    if "name" in data:
        duplicate = db.execute(
            select(Job).where(Job.name == data["name"], Job.id != job_id)
        ).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="任务名称已存在")
    for key, value in data.items():
        setattr(job, key, value)
    db.commit()
    db.refresh(job)
    _reschedule(db, job.id)
    return job_out(job)


@router.delete("/{job_id}")
def delete_job(job_id: int, db: Session = Depends(get_db)):
    job = _get(db, job_id)
    db.execute(JobRun.__table__.delete().where(JobRun.job_id == job_id))
    db.delete(job)
    db.commit()
    _reschedule(db, job_id)
    return {"ok": True}


@router.post("/{job_id}/run")
def run_now(job_id: int, db: Session = Depends(get_db)):
    job = _get(db, job_id)
    run = run_job_now(db, job)
    return job_run_out(run)
