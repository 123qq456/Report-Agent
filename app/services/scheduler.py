"""APScheduler 调度与任务执行。"""
import logging
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.config import settings
from app.database import SessionLocal
from app.models import DataSource, Job, JobRun, Report
from app.services.alerts import evaluate_rules
from app.services.metadata import identify_tables, sync_metadata
from app.services.reports import generate_snapshot
from app.utils import json_dumps, now

logger = logging.getLogger("report_agent.scheduler")

try:
    _timezone = ZoneInfo(settings.timezone)
except Exception:  # noqa: BLE001
    _timezone = None

scheduler = BackgroundScheduler(timezone=_timezone or settings.timezone)


def validate_cron(cron: str) -> None:
    CronTrigger.from_crontab(cron, timezone=_timezone)


def _add_job(job: Job) -> None:
    scheduler.add_job(
        execute_job,
        trigger=CronTrigger.from_crontab(job.cron, timezone=_timezone),
        args=[job.id],
        id=f"job-{job.id}",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )


def reload_jobs(db) -> int:
    if not settings.scheduler_enabled:
        return 0
    scheduler.remove_all_jobs()
    jobs = (
        db.execute(select(Job).where(Job.enabled.is_(True))).scalars().all()
    )
    scheduled = 0
    for job in jobs:
        try:
            _add_job(job)
            scheduled += 1
        except Exception:  # noqa: BLE001
            logger.exception("调度任务注册失败：%s", job.name)
    return scheduled


def start_scheduler() -> None:
    if not settings.scheduler_enabled or scheduler.running:
        return
    with SessionLocal() as db:
        reload_jobs(db)
    scheduler.start()
    logger.info("调度器已启动")


def shutdown_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)


def _execute(db, job: Job) -> tuple[str, str, dict]:
    if job.type == "report":
        if not job.target_id:
            raise ValueError("报表任务缺少 target_id")
        report = db.get(Report, job.target_id)
        if report is None:
            raise ValueError(f"报表 #{job.target_id} 不存在")
        snapshot = generate_snapshot(
            db, report, biz_date=None, trigger=f"job:{job.id}"
        )
        return (
            "success",
            f"已生成报表快照 #{snapshot.id}（{report.name} / {snapshot.biz_date}）",
            {"snapshot_id": snapshot.id, "biz_date": snapshot.biz_date},
        )

    if job.type == "alert_check":
        results = evaluate_rules(db)
        firing = [item for item in results if item.get("status") == "firing"]
        return (
            "success",
            f"检查 {len(results)} 条告警规则，触发 {len(firing)} 条",
            {"results": results},
        )

    if job.type == "metadata_sync":
        if not job.target_id:
            raise ValueError("元数据同步任务缺少 target_id")
        datasource = db.get(DataSource, job.target_id)
        if datasource is None:
            raise ValueError(f"数据源 #{job.target_id} 不存在")
        synced = sync_metadata(db, datasource)
        identified = identify_tables(db, datasource.id)
        return (
            "success",
            f"同步 {synced['synced']} 张表，移除 {synced['removed']} 张，识别 {identified['identified']} 张",
            {"sync": synced, "identify": identified},
        )

    raise ValueError(f"不支持的任务类型：{job.type}")


def _run_and_record(db, job: Job) -> JobRun:
    run = JobRun(job_id=job.id, status="running", started_at=now())
    db.add(run)
    db.commit()
    run_id = run.id
    job.last_status = "running"
    job.last_run_at = now()
    db.commit()

    try:
        status, message, detail = _execute(db, job)
    except Exception as exc:  # noqa: BLE001
        logger.exception("任务执行失败：%s", job.name)
        db.rollback()
        status, message, detail = "failed", str(exc)[:500], {}

    run = db.get(JobRun, run_id)
    job = db.get(Job, job.id)
    run.status = status
    run.message = message
    run.detail_json = json_dumps(detail)
    run.finished_at = now()
    job.last_status = status
    job.last_run_at = now()
    db.commit()
    return run


def execute_job(job_id: int) -> None:
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if job is None or not job.enabled:
            return
        _run_and_record(db, job)


def run_job_now(db, job: Job) -> JobRun:
    return _run_and_record(db, job)
