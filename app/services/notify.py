"""通知渠道发送：邮件 / 企业微信 / 微信公众号模板消息。"""
import smtplib
from email.message import EmailMessage

import httpx

from app.models import NotificationChannel, NotificationLog
from app.security import decrypt_text
from app.utils import json_loads


def _send_email(config: dict, subject: str, content: str) -> None:
    host = (config.get("smtp_host") or "").strip()
    from_addr = (config.get("from_addr") or config.get("username") or "").strip()
    to_addrs = config.get("to_addrs") or []
    if isinstance(to_addrs, str):
        to_addrs = [item.strip() for item in to_addrs.replace(";", ",").split(",")]
    to_addrs = [item for item in to_addrs if item]
    if not host or not from_addr or not to_addrs:
        raise ValueError("邮件渠道缺少 smtp_host / from_addr / to_addrs")

    port = int(config.get("smtp_port") or 465)
    use_ssl = bool(config.get("use_ssl", port == 465))
    username = config.get("username") or ""
    password = config.get("password") or ""

    message = EmailMessage()
    message["Subject"] = subject.replace("\n", " ")
    message["From"] = from_addr
    message["To"] = ", ".join(to_addrs)
    message.set_content(content)

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            if username:
                server.login(username, password)
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls()
            if username:
                server.login(username, password)
            server.send_message(message)


def _send_wecom(config: dict, subject: str, content: str) -> None:
    webhook = (config.get("webhook_url") or "").strip()
    if not webhook.startswith("https://"):
        raise ValueError("企业微信渠道缺少有效的 webhook_url")
    payload = {
        "msgtype": "markdown",
        "markdown": {"content": f"**{subject}**\n\n{content}"},
    }
    response = httpx.post(webhook, json=payload, timeout=10, trust_env=False)
    response.raise_for_status()
    data = response.json()
    if data.get("errcode") not in (0, None):
        raise ValueError(f"企业微信返回错误：{data.get('errmsg')}")


def _send_wechat(config: dict, subject: str, content: str) -> None:
    app_id = config.get("app_id")
    app_secret = config.get("app_secret")
    template_id = config.get("template_id")
    openid = config.get("openid")
    if not all([app_id, app_secret, template_id, openid]):
        raise ValueError("微信渠道缺少 app_id / app_secret / template_id / openid")

    token_resp = httpx.get(
        "https://api.weixin.qq.com/cgi-bin/token",
        params={
            "grant_type": "client_credential",
            "appid": app_id,
            "secret": app_secret,
        },
        timeout=10,
        trust_env=False,
    )
    token_data = token_resp.json()
    access_token = token_data.get("access_token")
    if not access_token:
        raise ValueError(f"获取微信 access_token 失败：{token_data.get('errmsg')}")

    data = config.get("data") or {
        "first": {"value": subject[:100]},
        "keyword1": {"value": content[:300]},
        "remark": {"value": "来自报表智能体"},
    }
    payload = {
        "touser": openid,
        "template_id": template_id,
        "url": config.get("url", ""),
        "data": data,
    }
    response = httpx.post(
        "https://api.weixin.qq.com/cgi-bin/message/template/send",
        params={"access_token": access_token},
        json=payload,
        timeout=10,
        trust_env=False,
    )
    result = response.json()
    if result.get("errcode") not in (0, None):
        raise ValueError(f"微信模板消息发送失败：{result.get('errmsg')}")


def _send(channel_type: str, config: dict, subject: str, content: str) -> None:
    if channel_type == "email":
        _send_email(config, subject, content)
    elif channel_type == "wecom":
        _send_wecom(config, subject, content)
    elif channel_type == "wechat":
        _send_wechat(config, subject, content)
    else:
        raise ValueError(f"不支持的通知渠道类型：{channel_type}")


def dispatch(
    db,
    channel_ids: list[int],
    subject: str,
    content: str,
    event_id: int | None = None,
) -> list[dict]:
    results = []
    for channel_id in channel_ids or []:
        channel = db.get(NotificationChannel, channel_id)
        error = ""
        if channel is None:
            status = "skipped"
            error = "渠道不存在"
        elif not channel.enabled:
            status = "skipped"
            error = "渠道已停用"
        else:
            try:
                config = json_loads(decrypt_text(channel.config_enc), {})
                _send(channel.type, config, subject, content)
                status = "success"
            except Exception as exc:  # noqa: BLE001
                status = "failed"
                error = str(exc)[:500]
        db.add(
            NotificationLog(
                channel_id=channel_id,
                event_id=event_id,
                subject=subject[:200],
                status=status,
                error=error,
            )
        )
        results.append(
            {
                "channel_id": channel_id,
                "channel_name": channel.name if channel else "",
                "status": status,
                "error": error,
            }
        )
    db.commit()
    return results
