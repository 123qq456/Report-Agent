from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AlertRule, NotificationChannel, NotificationLog
from app.schemas import ChannelIn, ChannelTestIn, ChannelUpdate
from app.security import encrypt_text
from app.serializers import channel_out, notification_log_out
from app.services import notify
from app.utils import json_dumps, json_loads

router = APIRouter(prefix="/notifications", tags=["通知渠道"])

_REQUIRED_KEYS = {
    "email": ["smtp_host", "to_addrs"],
    "wecom": ["webhook_url"],
    "wechat": ["app_id", "app_secret", "template_id", "openid"],
}


def _get(db: Session, channel_id: int) -> NotificationChannel:
    channel = db.get(NotificationChannel, channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="通知渠道不存在")
    return channel


def _validate_config(channel_type: str, config: dict) -> None:
    missing = [
        key for key in _REQUIRED_KEYS.get(channel_type, []) if not config.get(key)
    ]
    if missing:
        raise HTTPException(
            status_code=400, detail=f"缺少必要配置：{', '.join(missing)}"
        )


@router.post("/channels")
def create_channel(payload: ChannelIn, db: Session = Depends(get_db)):
    _validate_config(payload.type, payload.config)
    duplicate = db.execute(
        select(NotificationChannel).where(NotificationChannel.name == payload.name)
    ).scalar_one_or_none()
    if duplicate:
        raise HTTPException(status_code=409, detail="渠道名称已存在")
    channel = NotificationChannel(
        name=payload.name,
        type=payload.type,
        config_enc=encrypt_text(json_dumps(payload.config)),
        enabled=payload.enabled,
    )
    db.add(channel)
    db.commit()
    db.refresh(channel)
    return channel_out(channel)


@router.get("/channels")
def list_channels(db: Session = Depends(get_db)):
    channels = (
        db.execute(select(NotificationChannel).order_by(NotificationChannel.id))
        .scalars()
        .all()
    )
    return [channel_out(channel) for channel in channels]


@router.get("/logs")
def list_logs(limit: int = 50, db: Session = Depends(get_db)):
    logs = (
        db.execute(
            select(NotificationLog)
            .order_by(NotificationLog.created_at.desc())
            .limit(min(limit, 500))
        )
        .scalars()
        .all()
    )
    return [notification_log_out(log) for log in logs]


@router.get("/channels/{channel_id}")
def get_channel(channel_id: int, db: Session = Depends(get_db)):
    return channel_out(_get(db, channel_id))


@router.put("/channels/{channel_id}")
def update_channel(
    channel_id: int, payload: ChannelUpdate, db: Session = Depends(get_db)
):
    channel = _get(db, channel_id)
    data = payload.model_dump(exclude_unset=True)
    channel_type = data.get("type", channel.type)
    if "config" in data:
        config = data.pop("config") or {}
        _validate_config(channel_type, config)
        channel.config_enc = encrypt_text(json_dumps(config))
    if "name" in data:
        duplicate = db.execute(
            select(NotificationChannel).where(
                NotificationChannel.name == data["name"],
                NotificationChannel.id != channel_id,
            )
        ).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="渠道名称已存在")
    for key, value in data.items():
        setattr(channel, key, value)
    db.commit()
    db.refresh(channel)
    return channel_out(channel)


@router.delete("/channels/{channel_id}")
def delete_channel(channel_id: int, db: Session = Depends(get_db)):
    channel = _get(db, channel_id)
    for rule in db.execute(select(AlertRule)).scalars().all():
        channels = json_loads(rule.channels_json, [])
        if channel_id in channels:
            rule.channels_json = json_dumps(
                [item for item in channels if item != channel_id]
            )
    db.delete(channel)
    db.commit()
    return {"ok": True}


@router.post("/channels/{channel_id}/test")
def test_channel(
    channel_id: int,
    payload: ChannelTestIn | None = None,
    db: Session = Depends(get_db),
):
    channel = _get(db, channel_id)
    payload = payload or ChannelTestIn()
    results = notify.dispatch(
        db, [channel.id], payload.subject, payload.content, None
    )
    if not results:
        raise HTTPException(status_code=400, detail="发送失败")
    return results[0]
