from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AlertEvent, AlertRule, Metric, NotificationChannel
from app.schemas import (
    AlertCheckIn,
    AlertRuleIn,
    AlertRuleUpdate,
    EventActionIn,
)
from app.serializers import event_out, rule_out
from app.services.alerts import compare, evaluate_rules, threshold_desc
from app.utils import json_dumps, now

router = APIRouter(prefix="/alerts", tags=["告警"])


def _get_rule(db: Session, rule_id: int) -> AlertRule:
    rule = db.get(AlertRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="告警规则不存在")
    return rule


def _validate_rule(db: Session, metric_id: int, operator: str, threshold2, channels):
    metric = db.get(Metric, metric_id)
    if metric is None:
        raise HTTPException(status_code=400, detail="指标不存在")
    if operator == "between" and threshold2 is None:
        raise HTTPException(status_code=400, detail="between 需要 threshold2")
    if channels:
        found = set(
            db.execute(
                select(NotificationChannel.id).where(
                    NotificationChannel.id.in_(channels)
                )
            )
            .scalars()
            .all()
        )
        missing = [channel_id for channel_id in channels if channel_id not in found]
        if missing:
            raise HTTPException(status_code=400, detail=f"通知渠道不存在：{missing}")


@router.post("/rules")
def create_rule(payload: AlertRuleIn, db: Session = Depends(get_db)):
    _validate_rule(
        db, payload.metric_id, payload.operator, payload.threshold2, payload.channels
    )
    duplicate = db.execute(
        select(AlertRule).where(AlertRule.name == payload.name)
    ).scalar_one_or_none()
    if duplicate:
        raise HTTPException(status_code=409, detail="告警规则名称已存在")
    rule = AlertRule(
        name=payload.name,
        metric_id=payload.metric_id,
        operator=payload.operator,
        threshold1=payload.threshold1,
        threshold2=payload.threshold2,
        level=payload.level,
        channels_json=json_dumps(payload.channels),
        silence_minutes=payload.silence_minutes,
        enabled=payload.enabled,
        description=payload.description,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return rule_out(rule)


@router.get("/rules")
def list_rules(db: Session = Depends(get_db)):
    rules = db.execute(select(AlertRule).order_by(AlertRule.id)).scalars().all()
    return [rule_out(rule) for rule in rules]


@router.get("/rules/{rule_id}")
def get_rule(rule_id: int, db: Session = Depends(get_db)):
    return rule_out(_get_rule(db, rule_id))


@router.put("/rules/{rule_id}")
def update_rule(
    rule_id: int, payload: AlertRuleUpdate, db: Session = Depends(get_db)
):
    rule = _get_rule(db, rule_id)
    data = payload.model_dump(exclude_unset=True)
    metric_id = data.get("metric_id", rule.metric_id)
    operator = data.get("operator", rule.operator)
    threshold2 = data.get("threshold2", rule.threshold2)
    channels = data.get("channels", None)
    _validate_rule(db, metric_id, operator, threshold2, channels or [])
    if "name" in data:
        duplicate = db.execute(
            select(AlertRule).where(
                AlertRule.name == data["name"], AlertRule.id != rule_id
            )
        ).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="告警规则名称已存在")
    if "channels" in data:
        rule.channels_json = json_dumps(data.pop("channels"))
    for key, value in data.items():
        setattr(rule, key, value)
    db.commit()
    db.refresh(rule)
    return rule_out(rule)


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: int, db: Session = Depends(get_db)):
    rule = _get_rule(db, rule_id)
    db.execute(AlertEvent.__table__.delete().where(AlertEvent.rule_id == rule_id))
    db.delete(rule)
    db.commit()
    return {"ok": True}


@router.post("/rules/{rule_id}/test")
def test_rule(
    rule_id: int,
    value: float = Body(embed=True, description="用于测试的指标值"),
    db: Session = Depends(get_db),
):
    rule = _get_rule(db, rule_id)
    metric = db.get(Metric, rule.metric_id)
    unit = metric.unit if metric else ""
    return {
        "matched": compare(rule.operator, value, rule.threshold1, rule.threshold2),
        "threshold": threshold_desc(rule, unit),
        "value": value,
    }


@router.post("/check")
def check(payload: AlertCheckIn | None = None, db: Session = Depends(get_db)):
    payload = payload or AlertCheckIn()
    return evaluate_rules(db, payload.biz_date, payload.rule_ids)


@router.get("/events")
def list_events(
    status: str | None = None,
    level: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    query = select(AlertEvent)
    if status:
        query = query.where(AlertEvent.status == status)
    if level:
        query = query.where(AlertEvent.level == level)
    events = (
        db.execute(
            query.order_by(AlertEvent.created_at.desc()).limit(min(limit, 500))
        )
        .scalars()
        .all()
    )
    rule_ids = {event.rule_id for event in events}
    rules = {
        rule.id: rule.name
        for rule in db.execute(
            select(AlertRule).where(AlertRule.id.in_(rule_ids))
        )
        .scalars()
        .all()
    }
    return [event_out(event, rules.get(event.rule_id, "")) for event in events]


@router.post("/events/{event_id}/ack")
def ack_event(
    event_id: int, payload: EventActionIn, db: Session = Depends(get_db)
):
    event = db.get(AlertEvent, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="告警事件不存在")
    if event.status == "closed":
        raise HTTPException(status_code=409, detail="事件已关闭")
    event.status = "acknowledged"
    event.acked_at = now()
    event.acked_by = payload.actor
    db.commit()
    db.refresh(event)
    return event_out(event)


@router.post("/events/{event_id}/close")
def close_event(
    event_id: int, payload: EventActionIn, db: Session = Depends(get_db)
):
    event = db.get(AlertEvent, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="告警事件不存在")
    event.status = "closed"
    if not event.acked_by:
        event.acked_by = payload.actor
        event.acked_at = now()
    db.commit()
    db.refresh(event)
    return event_out(event)
