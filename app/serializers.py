"""ORM 对象到 API 字典的序列化。"""
from app.models import (
    AlertEvent,
    AlertRule,
    DataSource,
    Job,
    JobRun,
    Metric,
    NotificationChannel,
    NotificationLog,
    Report,
    ReportSnapshot,
    TableMeta,
)
from app.security import decrypt_text, mask_secret
from app.utils import json_loads

_SECRET_KEYS = {
    "password",
    "app_secret",
    "secret",
    "token",
    "webhook_url",
    "api_key",
    "smtp_password",
}


def _mask_config(value):
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            if isinstance(item, str) and key.lower() in _SECRET_KEYS:
                masked[key] = mask_secret(item)
            else:
                masked[key] = _mask_config(item)
        return masked
    if isinstance(value, list):
        return [_mask_config(item) for item in value]
    return value


def datasource_out(ds: DataSource) -> dict:
    return {
        "id": ds.id,
        "name": ds.name,
        "type": ds.type,
        "host": ds.host,
        "port": ds.port,
        "database": ds.database,
        "username": ds.username,
        "options": json_loads(ds.options_json, {}),
        "has_password": bool(ds.password_enc),
        "enabled": ds.enabled,
        "created_at": ds.created_at.isoformat(),
    }


def table_out(table: TableMeta) -> dict:
    return {
        "id": table.id,
        "datasource_id": table.datasource_id,
        "schema_name": table.schema_name,
        "table_name": table.table_name,
        "table_type": table.table_type,
        "table_comment": table.table_comment,
        "columns": json_loads(table.columns_json, []),
        "row_count": table.row_count,
        "theme": table.theme,
        "confidence": table.confidence,
        "confirmed": table.confirmed,
        "updated_at": table.updated_at.isoformat(),
    }


def metric_out(metric: Metric) -> dict:
    return {
        "id": metric.id,
        "datasource_id": metric.datasource_id,
        "name": metric.name,
        "code": metric.code,
        "category": metric.category,
        "description": metric.description,
        "sql_template": metric.sql_template,
        "unit": metric.unit,
        "decimals": metric.decimals,
        "direction": metric.direction,
        "dimensions": json_loads(metric.dimensions_json, []),
        "status": metric.status,
        "version": metric.version,
        "created_at": metric.created_at.isoformat(),
        "updated_at": metric.updated_at.isoformat(),
    }


def report_out(report: Report) -> dict:
    return {
        "id": report.id,
        "name": report.name,
        "description": report.description,
        "metric_ids": json_loads(report.metric_ids_json, []),
        "layout": report.layout,
        "created_at": report.created_at.isoformat(),
    }


def snapshot_out(snapshot: ReportSnapshot, with_payload: bool = False) -> dict:
    data = {
        "id": snapshot.id,
        "report_id": snapshot.report_id,
        "biz_date": snapshot.biz_date,
        "trigger": snapshot.trigger,
        "created_at": snapshot.created_at.isoformat(),
    }
    if with_payload:
        data["payload"] = json_loads(snapshot.payload_json, {})
    return data


def job_out(job: Job) -> dict:
    return {
        "id": job.id,
        "name": job.name,
        "type": job.type,
        "cron": job.cron,
        "target_id": job.target_id,
        "enabled": job.enabled,
        "last_status": job.last_status,
        "last_run_at": job.last_run_at.isoformat() if job.last_run_at else None,
        "created_at": job.created_at.isoformat(),
    }


def job_run_out(run: JobRun) -> dict:
    return {
        "id": run.id,
        "job_id": run.job_id,
        "status": run.status,
        "message": run.message,
        "detail": json_loads(run.detail_json, {}),
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


def rule_out(rule: AlertRule) -> dict:
    return {
        "id": rule.id,
        "name": rule.name,
        "metric_id": rule.metric_id,
        "operator": rule.operator,
        "threshold1": rule.threshold1,
        "threshold2": rule.threshold2,
        "level": rule.level,
        "channels": json_loads(rule.channels_json, []),
        "silence_minutes": rule.silence_minutes,
        "enabled": rule.enabled,
        "description": rule.description,
        "created_at": rule.created_at.isoformat(),
    }


def event_out(event: AlertEvent, rule_name: str = "") -> dict:
    return {
        "id": event.id,
        "rule_id": event.rule_id,
        "rule_name": rule_name,
        "metric_id": event.metric_id,
        "biz_date": event.biz_date,
        "value": event.value,
        "threshold_desc": event.threshold_desc,
        "level": event.level,
        "status": event.status,
        "message": event.message,
        "created_at": event.created_at.isoformat(),
        "acked_at": event.acked_at.isoformat() if event.acked_at else None,
        "acked_by": event.acked_by,
    }


def channel_out(channel: NotificationChannel) -> dict:
    config_masked = {}
    error = ""
    try:
        config_masked = _mask_config(json_loads(decrypt_text(channel.config_enc), {}))
    except ValueError as exc:
        error = str(exc)
    return {
        "id": channel.id,
        "name": channel.name,
        "type": channel.type,
        "config_masked": config_masked,
        "config_error": error,
        "enabled": channel.enabled,
        "created_at": channel.created_at.isoformat(),
    }


def notification_log_out(log: NotificationLog) -> dict:
    return {
        "id": log.id,
        "channel_id": log.channel_id,
        "event_id": log.event_id,
        "subject": log.subject,
        "status": log.status,
        "error": log.error,
        "created_at": log.created_at.isoformat(),
    }
