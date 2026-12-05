"""告警规则比较、检查、通知与恢复。"""
from datetime import timedelta

from sqlalchemy import select

from app.models import AlertEvent, AlertRule, Metric
from app.services import notify
from app.services.metrics import compute_metric
from app.utils import default_biz_date, json_loads, now, valid_date

_OPERATOR_TEXT = {
    "gt": ">",
    "ge": ">=",
    "lt": "<",
    "le": "<=",
    "eq": "=",
    "between": "介于",
}


def compare(operator: str, value: float, threshold1: float, threshold2: float | None = None) -> bool:
    if operator == "gt":
        return value > threshold1
    if operator == "ge":
        return value >= threshold1
    if operator == "lt":
        return value < threshold1
    if operator == "le":
        return value <= threshold1
    if operator == "eq":
        return value == threshold1
    if operator == "between":
        if threshold2 is None:
            raise ValueError("between 运算符需要 threshold2")
        low, high = sorted((threshold1, threshold2))
        return low <= value <= high
    raise ValueError(f"不支持的运算符：{operator}")


def threshold_desc(rule: AlertRule, unit: str = "") -> str:
    suffix = f" {unit}" if unit else ""
    if rule.operator == "between":
        return f"介于 {rule.threshold1:g}{suffix} 与 {rule.threshold2:g}{suffix}"
    return f"{_OPERATOR_TEXT.get(rule.operator, rule.operator)} {rule.threshold1:g}{suffix}"


def _open_events(db, rule_id: int) -> list[AlertEvent]:
    return (
        db.execute(
            select(AlertEvent).where(
                AlertEvent.rule_id == rule_id,
                AlertEvent.status.in_(["firing", "acknowledged"]),
            )
        )
        .scalars()
        .all()
    )


def _fmt(value: float | None, unit: str) -> str:
    if value is None:
        return "无数据"
    return f"{value:g} {unit}".strip()


def evaluate_rules(
    db, biz_date: str | None = None, rule_ids: list[int] | None = None
) -> list[dict]:
    biz_date = valid_date(biz_date or default_biz_date())
    query = select(AlertRule).where(AlertRule.enabled.is_(True))
    if rule_ids:
        query = query.where(AlertRule.id.in_(rule_ids))
    rules = db.execute(query).scalars().all()

    results: list[dict] = []
    for rule in rules:
        metric = db.get(Metric, rule.metric_id)
        if metric is None:
            results.append(
                {
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "status": "error",
                    "error": "规则绑定的指标不存在",
                }
            )
            continue
        try:
            computed = compute_metric(db, metric, biz_date, persist=True)
        except Exception as exc:  # noqa: BLE001
            results.append(
                {
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "status": "error",
                    "error": str(exc)[:300],
                }
            )
            continue

        value = computed["value"]
        if value is None:
            results.append(
                {
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "status": "no_data",
                    "value": None,
                    "biz_date": biz_date,
                }
            )
            continue

        matched = compare(rule.operator, value, rule.threshold1, rule.threshold2)
        open_events = _open_events(db, rule.id)
        channels = json_loads(rule.channels_json, [])
        desc = threshold_desc(rule, metric.unit)
        base = {
            "rule_id": rule.id,
            "rule_name": rule.name,
            "metric": metric.name,
            "value": value,
            "biz_date": biz_date,
            "matched": matched,
        }

        if matched:
            if open_events:
                results.append({**base, "status": "duplicate"})
                continue
            recent = db.execute(
                select(AlertEvent)
                .where(
                    AlertEvent.rule_id == rule.id,
                    AlertEvent.created_at
                    >= now() - timedelta(minutes=max(rule.silence_minutes, 0)),
                )
                .limit(1)
            ).scalar_one_or_none()
            if recent is not None and rule.silence_minutes > 0:
                results.append({**base, "status": "silenced"})
                continue

            message = (
                f"【{rule.level}】{rule.name}\n"
                f"指标：{metric.name}\n"
                f"数据日期：{biz_date}\n"
                f"当前值：{_fmt(value, metric.unit)}\n"
                f"触发条件：{desc}\n"
                f"来源：报表智能体"
            )
            event = AlertEvent(
                rule_id=rule.id,
                metric_id=metric.id,
                biz_date=biz_date,
                value=value,
                threshold_desc=desc,
                level=rule.level,
                status="firing",
                message=message,
            )
            db.add(event)
            db.flush()
            notifications = notify.dispatch(
                db, channels, f"[{rule.level}] {rule.name}", message, event.id
            )
            results.append(
                {
                    **base,
                    "status": "firing",
                    "event_id": event.id,
                    "notifications": notifications,
                }
            )
            continue

        if open_events:
            for event in open_events:
                event.status = "closed"
                event.message = f"{event.message}\n指标已恢复，自动关闭。"
            recovery = (
                f"【恢复】{rule.name}\n"
                f"指标：{metric.name}\n"
                f"数据日期：{biz_date}\n"
                f"当前值：{_fmt(value, metric.unit)}\n"
                f"已恢复正常，相关告警自动关闭。"
            )
            notifications = notify.dispatch(
                db, channels, f"[恢复] {rule.name}", recovery, None
            )
            results.append(
                {
                    **base,
                    "status": "recovered",
                    "closed_events": len(open_events),
                    "notifications": notifications,
                }
            )
            continue

        results.append({**base, "status": "normal"})

    db.commit()
    return results
