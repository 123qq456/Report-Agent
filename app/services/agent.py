"""智能问答：规则路由优先，可选大模型 NL2SQL 兜底。"""
import calendar
import json
import re
from datetime import date, timedelta

import httpx
from sqlalchemy import select

from app.config import settings
from app.models import (
    AlertEvent,
    AlertRule,
    DataSource,
    Job,
    Metric,
    MetricValue,
    NotificationChannel,
    Report,
    TableMeta,
)
from app.services.alerts import evaluate_rules, threshold_desc
from app.services.connectors import execute_readonly
from app.services.metrics import compute_metric
from app.services.reports import generate_snapshot
from app.services.scheduler import reload_jobs
from app.utils import default_biz_date, json_dumps, json_loads, now, valid_date

_METRIC_ALIASES = {
    "不良率": "不良贷款率",
    "不良占比": "不良贷款率",
    "逾期率": "M1逾期率",
    "不良余额": "不良贷款余额",
    "客户数": "在贷客户数",
    "客户数量": "在贷客户数",
    "多少客户": "在贷客户数",
    "在贷客户": "在贷客户数",
    "户均": "户均借据金额",
    "平均借据": "户均借据金额",
}


def parse_biz_date(text: str, explicit: str | None = None) -> str:
    if explicit:
        return valid_date(explicit)
    matched = re.search(r"\d{4}-\d{2}-\d{2}", text or "")
    if matched:
        return valid_date(matched.group(0))
    today = date.today()
    if "昨天" in text:
        return (today - timedelta(days=1)).isoformat()
    if "今天" in text:
        return today.isoformat()
    if "上月" in text:
        return (today.replace(day=1) - timedelta(days=1)).isoformat()
    return default_biz_date()


def find_metrics(
    db, text: str, datasource_id: int | None = None
) -> list[Metric]:
    expanded = text or ""
    for alias, full_name in _METRIC_ALIASES.items():
        if alias in expanded:
            expanded = expanded + full_name
    lowered = expanded.lower()
    query = select(Metric)
    if datasource_id is not None:
        query = query.where(Metric.datasource_id == datasource_id)
    metrics = db.execute(query).scalars().all()
    matched = [
        metric
        for metric in metrics
        if metric.name in expanded or metric.code.lower() in lowered
    ]
    matched.sort(key=lambda metric: len(metric.name), reverse=True)
    seen = set()
    result = []
    for metric in matched:
        if metric.id not in seen:
            seen.add(metric.id)
            result.append(metric)
    return result


def find_metric(db, text: str, datasource_id: int | None = None) -> Metric | None:
    metrics = find_metrics(db, text, datasource_id)
    return metrics[0] if metrics else None


def find_report(db, text: str) -> Report | None:
    reports = db.execute(select(Report)).scalars().all()
    for report in reports:
        if report.name in text:
            return report
    return reports[0] if len(reports) == 1 else None


def _followup_metric(db, history, datasource_id: int | None) -> Metric | None:
    for turn in reversed(history or []):
        role = turn.get("role") if isinstance(turn, dict) else getattr(turn, "role", "")
        if role != "user":
            continue
        content = (
            turn.get("content") if isinstance(turn, dict) else getattr(turn, "content", "")
        ) or ""
        metric = find_metric(db, content, datasource_id)
        if metric is not None:
            return metric
    return None


def _is_followup(message: str) -> bool:
    text = message.strip()
    markers = ("呢", "那", "换成", "改成", "再查", "再看", "同样", "这个", "它")
    return len(text) <= 24 and any(marker in text for marker in markers)


def _followup_metrics(db, history, datasource_id: int | None) -> list[Metric]:
    for turn in reversed(history or []):
        role = turn.get("role") if isinstance(turn, dict) else getattr(turn, "role", "")
        if role != "user":
            continue
        content = (
            turn.get("content") if isinstance(turn, dict) else getattr(turn, "content", "")
        ) or ""
        metrics = find_metrics(db, content, datasource_id)
        if len(metrics) >= 2:
            return metrics
    return []


def _sync_tables(db, datasource_id: int | None) -> list[TableMeta]:
    query = select(TableMeta).order_by(TableMeta.confirmed.desc(), TableMeta.id)
    if datasource_id is not None:
        query = query.where(TableMeta.datasource_id == datasource_id)
    return list(db.execute(query).scalars().all())


def _table_list_answer(db, datasource: DataSource | None) -> dict:
    tables = _sync_tables(db, datasource.id if datasource is not None else None)
    if not tables:
        return {
            "intent": "meta",
            "answer": "当前数据库还没有同步表结构。请先在「数据源」页执行「同步识别」。",
            "data": None,
            "sources": [],
        }
    lines = [f"当前数据库已同步 {len(tables)} 张表："]
    for table in tables[:20]:
        mark = "已确认" if table.confirmed else "待确认"
        lines.append(
            f"- {table.table_name}（主题：{table.theme}，{mark}）"
            f"{'：' + table.table_comment if table.table_comment else ''}"
        )
    return {
        "intent": "meta",
        "answer": "\n".join(lines),
        "data": {
            "columns": ["表名", "主题", "状态", "说明"],
            "rows": [
                [
                    table.table_name,
                    table.theme,
                    "已确认" if table.confirmed else "待确认",
                    table.table_comment or "",
                ]
                for table in tables[:20]
            ],
            "truncated": len(tables) > 20,
        },
        "sources": [{"type": "table_meta", "count": len(tables)}],
    }


def _table_preview_answer(
    db, message: str, datasource: DataSource | None, datasource_id: int | None
) -> dict | None:
    if datasource is None:
        return None
    lowered = message.lower()
    wants_data = any(
        word in message
        for word in ("查看", "看看", "看一下", "前", "行", "条", "样本", "明细", "数据", "记录")
    )
    if not wants_data:
        return None
    tables = _sync_tables(db, datasource_id)
    matched = None
    for table in sorted(tables, key=lambda item: len(item.table_name), reverse=True):
        name = (table.table_name or "").lower()
        if name and name in lowered:
            matched = table
            break
    if matched is None:
        for table in tables:
            theme = table.theme or ""
            if theme and theme != "其他" and theme in message:
                matched = table
                break
    if matched is None or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", matched.table_name):
        return None

    limit_match = re.search(r"前\s*(\d+)", message) or re.search(
        r"(\d+)\s*(?:行|条|笔|个)", message
    )
    limit = int(limit_match.group(1)) if limit_match else 10
    limit = max(1, min(limit, 50))
    sql = f"SELECT * FROM {matched.table_name} LIMIT {limit}"
    result = execute_readonly(datasource, sql, max_rows=limit)
    return {
        "intent": "table",
        "answer": (
            f"已从表「{matched.table_name}」读取前 {limit} 行（只读）。"
            f"{'表说明：' + matched.table_comment if matched.table_comment else ''}"
        ),
        "data": {
            "columns": result["columns"],
            "rows": result["rows"],
            "truncated": result["truncated"],
        },
        "sources": [
            {
                "type": "table_preview",
                "table": matched.table_name,
                "theme": matched.theme,
                "sql": result["sql"],
            }
        ],
    }


def _alert_check_answer(
    db, biz_date: str, datasource_id: int | None = None
) -> dict:
    query = select(AlertRule).where(AlertRule.enabled.is_(True))
    if datasource_id is not None:
        query = query.where(
            AlertRule.metric_id.in_(
                select(Metric.id).where(Metric.datasource_id == datasource_id)
            )
        )
    rules = db.execute(query).scalars().all()
    if not rules:
        return {
            "intent": "alert_check",
            "answer": "当前数据库没有启用的告警规则，请先在「告警规则」中配置阈值。",
            "data": None,
            "sources": [],
        }
    results = evaluate_rules(db, biz_date, [rule.id for rule in rules])
    counts: dict[str, int] = {}
    for item in results:
        status = item.get("status", "unknown")
        counts[status] = counts.get(status, 0) + 1
    status_text = {
        "firing": "触发",
        "duplicate": "已存在未关闭告警",
        "silenced": "静默期跳过",
        "normal": "正常",
        "recovered": "恢复",
        "no_data": "无数据",
        "error": "异常",
    }
    summary = "、".join(
        f"{status_text.get(status, status)} {count} 条"
        for status, count in counts.items()
    )
    lines = [
        f"已完成告警巡检（数据日期 {biz_date}），共 {len(results)} 条规则：{summary}。"
    ]
    for item in results:
        if item.get("status") not in ("firing", "recovered"):
            continue
        lines.append(
            f"- {status_text.get(item['status'], item['status'])}："
            f"[{next((rule.level for rule in rules if rule.id == item['rule_id']), '')}] "
            f"{item['rule_name']}，当前值 {item.get('value')}"
        )
    return {
        "intent": "alert_check",
        "answer": "\n".join(lines),
        "data": {
            "columns": ["规则", "状态", "当前值", "数据日期"],
            "rows": [
                [
                    item.get("rule_name", ""),
                    status_text.get(item.get("status", ""), item.get("status", "")),
                    item.get("value"),
                    item.get("biz_date", biz_date),
                ]
                for item in results
            ],
            "truncated": False,
        },
        "sources": [{"type": "alert_check", "count": len(results)}],
    }


_EVENT_STATUS_TEXT = {
    "firing": "触发中",
    "acknowledged": "已确认",
    "closed": "已关闭",
}


def _alert_action_answer(
    db, message: str, datasource_id: int | None
) -> dict | None:
    if not any(word in message for word in ("告警", "预警")):
        return None
    if any(
        word in message
        for word in ("吗", "么", "怎么", "如何", "为什么", "哪些", "多少", "是否", "有没有")
    ) or message.rstrip().endswith(("？", "?")):
        return None
    if any(word in message for word in ("关闭", "关掉", "解决", "结案")):
        action = "close"
    elif any(word in message for word in ("确认", "认领", "响应")):
        action = "ack"
    else:
        return None

    query = select(AlertEvent).where(
        AlertEvent.status.in_(["firing", "acknowledged"])
    )
    if datasource_id is not None:
        query = query.where(
            AlertEvent.rule_id.in_(
                select(AlertRule.id).where(
                    AlertRule.metric_id.in_(
                        select(Metric.id).where(Metric.datasource_id == datasource_id)
                    )
                )
            )
        )
    events = (
        db.execute(query.order_by(AlertEvent.created_at.desc())).scalars().all()
    )
    if not events:
        return {
            "intent": "alert_action",
            "answer": "当前没有待处理的告警事件（触发中或已确认）。可以先执行一次「告警巡检」。",
            "data": None,
            "sources": [],
        }

    rules = {
        rule.id: rule
        for rule in db.execute(select(AlertRule)).scalars().all()
        if datasource_id is None or _rule_in_datasource(db, rule, datasource_id)
    }
    named = next((rule for rule in rules.values() if rule.name in message), None)
    level_match = re.search(r"[Pp]([0-3])", message)
    level = f"P{level_match.group(1)}" if level_match else None

    candidates = events
    if named is not None:
        candidates = [event for event in candidates if event.rule_id == named.id]
    if level:
        candidates = [event for event in candidates if event.level == level]
    if not candidates:
        if named is not None:
            answer = f"规则「{named.name}」当前没有未关闭的告警事件。"
        elif level:
            answer = f"当前没有 {level} 级别的待处理告警事件。"
        else:
            answer = "当前没有符合条件的待处理告警事件。"
        return {
            "intent": "alert_action",
            "answer": answer,
            "data": None,
            "sources": [],
        }

    event = candidates[0]
    rule_name = rules.get(event.rule_id).name if event.rule_id in rules else f"规则#{event.rule_id}"
    if action == "ack":
        if event.status == "acknowledged":
            answer = f"最新告警 #{event.id}「{rule_name}」已经是确认状态，无需重复确认。"
        else:
            event.status = "acknowledged"
            event.acked_at = now()
            event.acked_by = "agent"
            db.commit()
            answer = (
                f"已确认告警 #{event.id}「{rule_name}」"
                f"（{event.level}，当前值 {event.value}，数据日期 {event.biz_date}），处理人 agent。"
            )
    else:
        event.status = "closed"
        if not event.acked_by:
            event.acked_by = "agent"
            event.acked_at = now()
        db.commit()
        answer = (
            f"已关闭告警 #{event.id}「{rule_name}」"
            f"（{event.level}，当前值 {event.value}）。"
            "若指标仍然满足条件，下次巡检会重新触发。"
        )
    return {
        "intent": "alert_action",
        "answer": answer,
        "data": {
            "columns": ["事件", "规则", "级别", "数值", "状态"],
            "rows": [
                [
                    event.id,
                    rule_name,
                    event.level,
                    event.value,
                    _EVENT_STATUS_TEXT.get(event.status, event.status),
                ]
            ],
            "truncated": False,
        },
        "sources": [
            {"type": "alert_event", "event_id": event.id, "action": action}
        ],
    }


def _rule_in_datasource(db, rule: AlertRule, datasource_id: int) -> bool:
    metric = db.get(Metric, rule.metric_id)
    return metric is not None and metric.datasource_id == datasource_id


_WEEKDAY_CRON = {
    "一": "mon", "二": "tue", "三": "wed", "四": "thu", "五": "fri", "六": "sat",
    "日": "sun", "天": "sun",
}
_JOB_TYPE_TEXT = {
    "report": "生成报表",
    "alert_check": "告警巡检",
    "metadata_sync": "同步表结构",
}


def _parse_schedule(message: str) -> dict | None:
    if "每小时" in message or "每隔一小时" in message:
        return {"kind": "hourly", "cron": "0 * * * *", "text": "每小时"}

    hour = None
    minute = 0
    clock = re.search(r"(\d{1,2})\s*[:：]\s*(\d{1,2})", message)
    if clock:
        hour, minute = int(clock.group(1)), int(clock.group(2))
    else:
        clock = re.search(r"(\d{1,2})\s*点\s*(\d{1,2})?", message)
        if clock:
            hour = int(clock.group(1))
            minute = int(clock.group(2)) if clock.group(2) else 0
    if hour is not None:
        if any(word in message for word in ("下午", "晚上", "傍晚")) and hour < 12:
            hour += 12
        if "中午" in message and hour < 11:
            hour += 12
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
    if hour is None:
        hour = 8

    weekday = re.search(r"(?:周|星期|礼拜)([一二三四五六日天])", message)
    if weekday:
        day = _WEEKDAY_CRON[weekday.group(1)]
        return {
            "kind": "weekly",
            "cron": f"{minute} {hour} * * {day}",
            "text": f"每周{weekday.group(1)}{hour:02d}:{minute:02d}",
        }

    if "每月" in message:
        day_match = re.search(r"每月\s*(\d{1,2})\s*[号日]", message)
        day = int(day_match.group(1)) if day_match else 1
        if not 1 <= day <= 31:
            return None
        return {
            "kind": "monthly",
            "cron": f"{minute} {hour} {day} * *",
            "text": f"每月{day}日{hour:02d}:{minute:02d}",
        }

    return {
        "kind": "daily",
        "cron": f"{minute} {hour} * * *",
        "text": f"每日{hour:02d}:{minute:02d}",
    }


def _create_job_answer(db, message: str, datasource_id: int | None) -> dict | None:
    schedule_words = ("每天", "每日", "每周", "每月", "每小时", "每隔一小时", "定时", "计划任务")
    if not any(word in message for word in schedule_words):
        return None
    has_action_hint = any(
        word in message for word in ("报表", "报告", "告警", "预警", "同步", "任务")
    )
    is_question = any(
        word in message
        for word in ("吗", "么", "怎么", "如何", "为什么", "哪些", "多少", "几点", "是否")
    ) or message.rstrip().endswith(("？", "?"))
    if is_question and has_action_hint:
        return {
            "intent": "help",
            "answer": (
                "定时任务需要陈述式指令，例如：每天早上 8 点生成风控日报、"
                "每小时执行告警巡检、每天 9 点同步表结构。"
            ),
            "data": None,
            "sources": [],
        }

    reports = db.execute(select(Report)).scalars().all()
    named_report = next((item for item in reports if item.name in message), None)
    job_type = None
    target_id = None
    action_text = ""

    if named_report is not None or "报表" in message or "报告" in message:
        if named_report is None and len(reports) > 1:
            names = "、".join(report.name for report in reports)
            return {
                "intent": "help",
                "answer": f"检测到多个报表，请指明要定时生成哪一个：{names}。",
                "data": None,
                "sources": [],
            }
        if named_report is None:
            named_report = reports[0] if reports else None
        if named_report is None:
            return {
                "intent": "help",
                "answer": "还没有配置报表，请先在「报表」页创建后再安排定时任务。",
                "data": None,
                "sources": [],
            }
        job_type = "report"
        target_id = named_report.id
        action_text = f"生成{named_report.name}"
    elif ("告警" in message or "预警" in message) and any(
        word in message for word in ("检查", "巡检", "跑", "执行")
    ):
        job_type = "alert_check"
        action_text = "执行告警巡检"
    elif "同步" in message and any(
        word in message for word in ("元数据", "表结构", "表信息", "库表")
    ):
        if datasource_id is None:
            return {
                "intent": "help",
                "answer": "同步表结构的定时任务需要先选择数据库，请开启新会话选择数据源后再试。",
                "data": None,
                "sources": [],
            }
        job_type = "metadata_sync"
        target_id = datasource_id
        action_text = "同步表结构"

    if job_type is None:
        return None

    schedule = _parse_schedule(message)
    if schedule is None:
        return {
            "intent": "help",
            "answer": (
                "没能识别执行时间，请这样描述：每天 8 点、每周一 9 点、"
                "每月 1 日 8 点或每小时。"
            ),
            "data": None,
            "sources": [],
        }

    existing = db.execute(
        select(Job).where(
            Job.type == job_type,
            Job.cron == schedule["cron"],
            Job.target_id == target_id,
        )
    ).scalars().first()
    if existing is not None:
        return {
            "intent": "job",
            "answer": (
                f"已存在相同计划的定时任务「{existing.name}」(#{existing.id})，"
                f"Cron {existing.cron}，未重复创建。你可以在「定时任务」页立即执行。"
            ),
            "data": None,
            "sources": [{"type": "job", "job_id": existing.id, "reused": True}],
        }

    base_name = f"{schedule['text']}{action_text}"
    name = base_name
    suffix = 2
    while (
        db.execute(select(Job).where(Job.name == name)).scalar_one_or_none()
        is not None
    ):
        name = f"{base_name}（{suffix}）"
        suffix += 1

    job = Job(
        name=name,
        type=job_type,
        cron=schedule["cron"],
        target_id=target_id,
        enabled=True,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    try:
        reload_jobs(db)
    except Exception:  # noqa: BLE001
        pass

    return {
        "intent": "job",
        "answer": (
            f"已创建定时任务「{job.name}」(#{job.id})，Cron 表达式 {job.cron}，已启用。\n"
            f"执行动作：{action_text}；时区：{settings.timezone}。\n"
            "你可以在「定时任务」页查看记录或立即执行一次。"
        ),
        "data": {
            "columns": ["任务", "类型", "Cron", "状态"],
            "rows": [
                [job.name, _JOB_TYPE_TEXT.get(job.type, job.type), job.cron, "已启用"]
            ],
            "truncated": False,
        },
        "sources": [{"type": "job", "job_id": job.id, "cron": job.cron}],
    }


_OP_WORDS = {
    "ge": ("不低于", "不少于", "达到"),
    "le": ("不高于", "不超过"),
    "lt": ("低于", "小于", "以下"),
    "gt": ("超过", "高于", "大于", "以上"),
}
_CHANNEL_WORDS = (("邮件", "email"), ("企业微信", "wecom"), ("企微", "wecom"), ("微信", "wechat"))
_CONFIG_HINTS = (
    "配置", "设置", "新增", "创建", "添加", "加个", "加一个", "帮我设", "建个", "弄个",
    "时告警", "就告警", "则告警",
)
_QUESTION_HINTS = ("吗", "么", "怎么", "如何", "为什么", "哪些", "多少", "是否", "有没有")


def _create_rule_answer(db, message: str, datasource_id: int | None) -> dict | None:
    if not any(word in message for word in ("告警", "预警")):
        return None
    if any(word in message for word in _QUESTION_HINTS) or message.rstrip().endswith(("？", "?")):
        return None
    config_hint = any(word in message for word in _CONFIG_HINTS) or bool(
        re.search(r"(当|如果|一旦).*(告警|预警)", message)
    )
    if not config_hint:
        return None
    metric = find_metric(db, message, datasource_id)
    if metric is None:
        return None

    if "介于" in message or "之间" in message:
        operator = "between"
    else:
        operator = next(
            (
                op
                for op, words in _OP_WORDS.items()
                if any(word in message for word in words)
            ),
            None,
        )
    if operator is None:
        return None

    cleaned = re.sub(r"[Pp][0-3]", " ", message)
    numbers = [float(value) for value in re.findall(r"\d+(?:\.\d+)?", cleaned)]
    if not numbers:
        return None
    threshold1 = numbers[0]
    threshold2 = numbers[1] if operator == "between" and len(numbers) > 1 else None
    if operator == "between" and threshold2 is None:
        return None
    level_match = re.search(r"[Pp]([0-3])", message)
    level = f"P{level_match.group(1)}" if level_match else "P2"

    existing = db.execute(
        select(AlertRule).where(
            AlertRule.metric_id == metric.id,
            AlertRule.operator == operator,
            AlertRule.threshold1 == threshold1,
        )
    ).scalars().first()
    if existing is not None:
        return {
            "intent": "alert_rule",
            "answer": (
                f"已存在相同条件的告警规则「{existing.name}」(#{existing.id})，级别 {existing.level}，"
                "未重复创建。你可以说「执行告警巡检」立即检查。"
            ),
            "data": None,
            "sources": [{"type": "alert_rule", "rule_id": existing.id, "reused": True}],
        }

    wanted_types = []
    for word, channel_type in _CHANNEL_WORDS:
        if word == "微信" and ("企业微信" in message or "企微" in message):
            continue
        if word in message and channel_type not in wanted_types:
            wanted_types.append(channel_type)
    channels = []
    if wanted_types:
        channels = list(
            db.execute(
                select(NotificationChannel).where(
                    NotificationChannel.enabled.is_(True),
                    NotificationChannel.type.in_(wanted_types),
                )
            ).scalars().all()
        )

    unit = metric.unit or ""
    op_text = {
        "gt": "超过", "ge": "不低于", "lt": "低于", "le": "不高于", "between": "介于",
    }[operator]
    if operator == "between":
        condition = f"介于 {threshold1:g} 和 {threshold2:g}{unit}"
    else:
        condition = f"{op_text} {threshold1:g}{unit}"
    name = f"{metric.name}{condition}告警"
    rule = AlertRule(
        name=name,
        metric_id=metric.id,
        operator=operator,
        threshold1=threshold1,
        threshold2=threshold2,
        level=level,
        channels_json=json_dumps([channel.id for channel in channels]),
        silence_minutes=60,
        enabled=True,
        description=f"由智能问答创建：当{metric.name}{condition}时告警。",
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)

    channel_text = (
        "、".join(channel.name for channel in channels)
        if channels
        else "未配置通知渠道，仅生成站内告警事件"
    )
    return {
        "intent": "alert_rule",
        "answer": (
            f"已创建告警规则「{rule.name}」(#{rule.id})，级别 {rule.level}，静默 60 分钟，已启用。\n"
            f"指标：{metric.name}；触发条件：{threshold_desc(rule, unit)}；通知：{channel_text}。\n"
            "你可以说「执行告警巡检」立即验证。"
        ),
        "data": {
            "columns": ["规则", "指标", "条件", "级别", "状态"],
            "rows": [[rule.name, metric.name, threshold_desc(rule, unit), rule.level, "已启用"]],
            "truncated": False,
        },
        "sources": [{"type": "alert_rule", "rule_id": rule.id, "created": True}],
    }


def _format_value(value: float | None, decimals: int, unit: str) -> str:
    if value is None:
        return "无数据"
    text = f"{value:,.{decimals}f}"
    return f"{text} {unit}".strip()


def _help_text(db, datasource: DataSource | None = None) -> str:
    query = select(Metric)
    if datasource is not None:
        query = query.where(Metric.datasource_id == datasource.id)
    metrics = db.execute(query).scalars().all()
    names = "、".join(metric.name for metric in metrics[:12]) or "暂无"
    scope = f"当前会话数据库：{datasource.name}。\n" if datasource is not None else ""
    return (
        scope
        + "我可以帮你：\n"
        "1. 查询指标，例如：昨天的不良贷款率是多少？\n"
        "2. 多轮追问，例如：那昨天呢？换成上月\n"
        "3. 报表：生成风控日报 / 把逾期率加到风控日报 / 查看包含哪些指标\n"
        "4. 告警：最近有哪些告警？/ 执行告警巡检 / 确认或关闭最新告警 / 配置规则\n"
        "5. 查看数据表：有哪些表？/ 查看借据表前 10 行（只读）\n"
        "6. 趋势、环比与对比：不良率最近 7 天趋势 / 不良率环比 / 对比不良率和逾期率\n"
        "7. 配置定时任务：每天 8 点生成风控日报 / 每小时执行告警巡检\n"
        "8. 配置大模型后，可用自然语言查询当前数据库中的已同步表（只读 SQL）。\n\n"
        f"当前指标：{names}"
    )


def _metric_answer(db, metric: Metric, biz_date: str) -> dict:
    result = compute_metric(db, metric, biz_date, persist=True)
    answer = (
        f"{metric.name}（数据日期 {biz_date}）："
        f"{_format_value(result['value'], metric.decimals, metric.unit)}。\n"
        f"来源：指标库「{metric.name}」({metric.code})，取 SQL 结果首行首个数值。"
    )
    return {
        "intent": "metric",
        "answer": answer,
        "data": {
            "columns": result["columns"],
            "rows": result["rows"],
            "truncated": result["truncated"],
        },
        "sources": [
            {
                "type": "metric",
                "metric_id": metric.id,
                "name": metric.name,
                "sql": result["sql"],
            }
        ],
    }


_PERIOD_WORDS = (
    "环比",
    "同比",
    "较上月",
    "比上月",
    "较上周",
    "比上周",
    "较昨日",
    "比昨日",
    "较昨天",
    "比昨天",
)


def _wants_period_compare(message: str) -> bool:
    return any(word in message for word in _PERIOD_WORDS)


def _period_compare_spec(message: str) -> dict:
    if "同比" in message:
        return {"mode": "同比", "label": "去年同期", "months": -12}
    if "上月" in message:
        return {"mode": "环比", "label": "上月同期", "months": -1}
    if "上周" in message:
        return {"mode": "环比", "label": "上周同期", "days": -7}
    return {"mode": "环比", "label": "上一日", "days": -1}


def _period_compare_anchor(message: str, explicit: str | None = None) -> str:
    """环比/同比的基准期默认取最新业务日，不因“上月”等词整体漂移。"""
    if explicit:
        return valid_date(explicit)
    matched = re.search(r"\d{4}-\d{2}-\d{2}", message or "")
    if matched:
        return valid_date(matched.group(0))
    if "今天" in message:
        return date.today().isoformat()
    if "昨天" in message:
        return (date.today() - timedelta(days=1)).isoformat()
    return default_biz_date()


def _shift_date(biz_date: str, months: int = 0, days: int = 0) -> str:
    value = date.fromisoformat(biz_date)
    if months:
        total = value.year * 12 + value.month - 1 + months
        year, month = divmod(total, 12)
        month += 1
        value = date(
            year, month, min(value.day, calendar.monthrange(year, month)[1])
        )
    if days:
        value += timedelta(days=days)
    return value.isoformat()


def _metric_value_on(db, metric: Metric, biz_date: str) -> tuple[float | None, str, str]:
    row = (
        db.execute(
            select(MetricValue)
            .where(
                MetricValue.metric_id == metric.id,
                MetricValue.biz_date == biz_date,
            )
            .order_by(MetricValue.created_at.desc())
            .limit(1)
        )
        .scalar_one_or_none()
    )
    if row is not None and row.value is not None:
        return row.value, "历史快照", ""
    result = compute_metric(db, metric, biz_date, persist=False)
    return result["value"], "实时计算", result["sql"]


def _period_compare_answer(db, metric: Metric, biz_date: str, message: str) -> dict:
    spec = _period_compare_spec(message)
    previous_date = _shift_date(
        biz_date,
        months=spec.get("months", 0),
        days=spec.get("days", 0),
    )
    current, current_source, current_sql = _metric_value_on(db, metric, biz_date)
    previous, previous_source, _ = _metric_value_on(db, metric, previous_date)
    label = f"{spec['mode']}（{spec['label']}）"

    if current is None or previous is None:
        missing = biz_date if current is None else previous_date
        return {
            "intent": "period_compare",
            "answer": f"{metric.name}{label}：无法计算，{missing} 没有可用数据。",
            "data": None,
            "sources": [
                {
                    "type": "period_compare",
                    "metric_id": metric.id,
                    "mode": spec["mode"],
                    "error": "no_data",
                }
            ],
        }

    diff = current - previous
    rate = diff / abs(previous) * 100 if previous else None
    if metric.unit == "%":
        change_text = f"{diff:+.{metric.decimals}f} 个百分点"
    else:
        change_text = f"{diff:+.{metric.decimals}f} {metric.unit}".strip()
    rate_text = f"{rate:+.2f}%" if rate is not None else "—"

    if round(diff, metric.decimals) == 0:
        verdict = "与上期持平"
    elif metric.direction == "down_is_good":
        verdict = "指标上升，风险承压" if diff > 0 else "指标下降，风险缓解"
    elif metric.direction == "up_is_good":
        verdict = "规模增长" if diff > 0 else "规模回落，需关注"
    else:
        verdict = "较上期上升" if diff > 0 else "较上期下降"

    answer = (
        f"{metric.name}{label}：{biz_date} 为 "
        f"{_format_value(current, metric.decimals, metric.unit)}，"
        f"{previous_date} 为 "
        f"{_format_value(previous, metric.decimals, metric.unit)}，"
        f"变化 {change_text}（{rate_text}），{verdict}。"
    )
    return {
        "intent": "period_compare",
        "answer": answer,
        "data": {
            "columns": ["指标", "当期", "对比期", "变化", "变化率"],
            "rows": [
                [
                    metric.name,
                    _format_value(current, metric.decimals, metric.unit),
                    _format_value(previous, metric.decimals, metric.unit),
                    change_text,
                    rate_text,
                ]
            ],
            "truncated": False,
        },
        "sources": [
            {
                "type": "period_compare",
                "metric_id": metric.id,
                "mode": spec["mode"],
                "current_date": biz_date,
                "previous_date": previous_date,
                "current_source": current_source,
                "previous_source": previous_source,
                "sql": current_sql,
            }
        ],
    }


def _wants_trend(message: str) -> bool:
    if any(word in message for word in ("趋势", "走势", "变化")):
        return True
    if re.search(r"(?:最近|近)\s*\d{1,2}\s*天", message):
        return True
    return any(
        word in message
        for word in ("近一周", "近两周", "最近一周", "最近两周", "近一个月", "最近一个月")
    )
def _trend_days(message: str) -> int:
    matched = re.search(r"(?:最近|近)\s*(\d{1,2})\s*天", message)
    if matched:
        days = int(matched.group(1))
    elif any(word in message for word in ("近两周", "最近两周")):
        days = 14
    elif any(word in message for word in ("近一个月", "最近一个月")):
        days = 30
    else:
        days = 7
    return max(2, min(days, 30))


_BREAKDOWN_PATTERNS = (
    r"按[^，。！？]{1,12}(统计|汇总|分组|排序|排名|降序|升序)",
    r"(每个|各个|各|每)[^，。！？]{1,12}"
    r"(多少|数量|金额|笔数|排名|排序|最高|最低|最多|最少|合计|总额)",
    r"(排名|降序|升序|从高到低|从低到高|从多到少|从少到多)",
)


def _wants_breakdown(message: str) -> bool:
    """分组/排序类分析问题应交给 NL2SQL，避免被单指标口径拦截。"""
    return any(re.search(pattern, message) for pattern in _BREAKDOWN_PATTERNS)


def _trend_answer(db, metric: Metric, biz_date: str, days: int) -> dict:
    end = date.fromisoformat(biz_date)
    daily = []
    last_sql = ""
    for offset in range(days - 1, -1, -1):
        day = (end - timedelta(days=offset)).isoformat()
        try:
            result = compute_metric(db, metric, day, persist=False)
            daily.append((day, result["value"]))
            last_sql = result["sql"]
        except Exception:  # noqa: BLE001
            daily.append((day, None))
    valid = [(day, value) for day, value in daily if value is not None]
    unit = metric.unit or ""
    suffix = f" {unit}" if unit else ""
    rows = [
        [day, _format_value(value, metric.decimals, unit)]
        for day, value in daily
    ]
    if not valid:
        answer = (
            f"{metric.name}最近 {days} 天没有取到有效数据，"
            "请检查指标 SQL 或数据日期。"
        )
    else:
        first_day, first_value = valid[0]
        last_day, last_value = valid[-1]
        best = max(valid, key=lambda item: item[1])
        worst = min(valid, key=lambda item: item[1])
        change = last_value - first_value
        answer = (
            f"{metric.name}近 {days} 天（{first_day} ~ {last_day}）："
            f"最新 {_format_value(last_value, metric.decimals, unit)}，"
            f"最高 {_format_value(best[1], metric.decimals, unit)}（{best[0]}），"
            f"最低 {_format_value(worst[1], metric.decimals, unit)}（{worst[0]}）。\n"
            f"区间变化 {change:+,.{metric.decimals}f}{suffix}"
        )
        if first_value:
            answer += f"（{change / abs(first_value) * 100:+.2f}%）"
        answer += "。"
        if metric.direction != "none" and change != 0:
            improving = (
                (metric.direction == "up_is_good" and change > 0)
                or (metric.direction == "down_is_good" and change < 0)
            )
            answer += "风险方向：向好。" if improving else "风险方向：转弱，请关注。"
    return {
        "intent": "trend",
        "answer": answer,
        "data": {
            "columns": ["日期", f"{metric.name}{suffix}"],
            "rows": rows,
            "truncated": False,
        },
        "sources": [
            {
                "type": "metric_trend",
                "metric_id": metric.id,
                "name": metric.name,
                "days": days,
                "sql": last_sql,
            }
        ],
    }


def _compare_answer(db, metrics: list[Metric], biz_date: str) -> dict:
    rows = []
    lines = []
    sources = []
    for metric in metrics[:6]:
        try:
            result = compute_metric(db, metric, biz_date, persist=False)
            value = result["value"]
            pretty = _format_value(value, metric.decimals, metric.unit)
            state = "ok" if value is not None else "empty"
            sources.append(
                {
                    "type": "metric",
                    "metric_id": metric.id,
                    "name": metric.name,
                    "sql": result["sql"],
                }
            )
        except Exception as exc:  # noqa: BLE001
            pretty = f"异常：{str(exc)[:80]}"
            state = "error"
        rows.append([metric.name, pretty, state])
        lines.append(f"- {metric.name}：{pretty}")
    return {
        "intent": "compare",
        "answer": f"{biz_date} 指标对比（{len(metrics)} 项）：\n" + "\n".join(lines),
        "data": {
            "columns": ["指标", "数值", "状态"],
            "rows": rows,
            "truncated": False,
        },
        "sources": sources,
    }


_REPORT_ADD_WORDS = (
    "添加", "加上", "加到", "加入", "增加", "加进", "放进", "放入", "输出到", "写到", "加个",
)
_REPORT_REMOVE_WORDS = ("移除", "去掉", "删除", "删掉", "去除", "拿掉")


def _resolve_report(db, message: str) -> tuple[Report | None, list[Report]]:
    reports = db.execute(select(Report)).scalars().all()
    named = next((report for report in reports if report.name in message), None)
    if named is not None:
        return named, reports
    if "报表" in message and len(reports) == 1:
        return reports[0], reports
    return None, reports


def _report_members(db, report: Report) -> tuple[list[int], dict[int, Metric]]:
    metric_ids = json_loads(report.metric_ids_json, [])
    metrics = {}
    if metric_ids:
        metrics = {
            metric.id: metric
            for metric in db.execute(
                select(Metric).where(Metric.id.in_(metric_ids))
            )
            .scalars()
            .all()
        }
    return metric_ids, metrics


def _report_edit_answer(
    db, message: str, datasource_id: int | None
) -> dict | None:
    if any(word in message for word in _REPORT_ADD_WORDS):
        action = "add"
    elif any(word in message for word in _REPORT_REMOVE_WORDS):
        action = "remove"
    else:
        return None
    report, reports = _resolve_report(db, message)
    if report is None:
        if "报表" in message:
            names = "、".join(item.name for item in reports) or "暂无报表"
            return {
                "intent": "report_edit",
                "answer": f"请指明要调整的报表，当前报表：{names}。",
                "data": None,
                "sources": [],
            }
        return None
    if message.rstrip().endswith(("？", "?")) or any(
        word in message for word in ("吗", "么")
    ):
        return {
            "intent": "report_edit",
            "answer": (
                "报表调整需要陈述式指令，例如：把逾期率加到风控日报、"
                "从风控日报移除逾期率。"
            ),
            "data": None,
            "sources": [],
        }

    metrics = find_metrics(db, message, datasource_id)
    if not metrics:
        query = select(Metric)
        if datasource_id is not None:
            query = query.where(Metric.datasource_id == datasource_id)
        available = db.execute(query).scalars().all()
        names = "、".join(metric.name for metric in available[:12]) or "暂无指标"
        return {
            "intent": "report_edit",
            "answer": f"没有识别到要调整的指标，当前可用指标：{names}。",
            "data": None,
            "sources": [],
        }

    metric_ids, _ = _report_members(db, report)
    changes = []
    for metric in metrics:
        if action == "add":
            if metric.id in metric_ids:
                changes.append((metric, "已在报表中"))
            else:
                metric_ids.append(metric.id)
                changes.append((metric, "已添加"))
        else:
            if metric.id in metric_ids:
                metric_ids.remove(metric.id)
                changes.append((metric, "已移除"))
            else:
                changes.append((metric, "不在报表中"))

    changed = any(status in ("已添加", "已移除") for _, status in changes)
    if changed:
        report.metric_ids_json = json_dumps(metric_ids)
        db.commit()
        db.refresh(report)
    _, members = _report_members(db, report)
    lines = [
        (
            f"已更新报表「{report.name}」："
            f"{'新增' if action == 'add' else '移除'} "
            f"{sum(1 for _, status in changes if status in ('已添加', '已移除'))} 个指标，"
            f"当前共 {len(json_loads(report.metric_ids_json, []))} 个指标。"
        )
        if changed
        else f"报表「{report.name}」未发生变化。"
    ]
    lines.extend(f"- {metric.name}：{status}" for metric, status in changes)
    if changed:
        lines.append("下次生成报表将使用新的指标集合。")
    current_names = "、".join(
        members[metric_id].name
        for metric_id in json_loads(report.metric_ids_json, [])
        if metric_id in members
    ) or "暂无指标"
    lines.append(f"当前指标：{current_names}")
    return {
        "intent": "report_edit",
        "answer": "\n".join(lines),
        "data": {
            "columns": ["指标", "结果"],
            "rows": [[metric.name, status] for metric, status in changes],
            "truncated": False,
        },
        "sources": [
            {
                "type": "report",
                "report_id": report.id,
                "metric_ids": json_loads(report.metric_ids_json, []),
            }
        ],
    }


def _report_view_answer(db, message: str) -> dict | None:
    if not any(word in message for word in ("包含", "有哪些指标", "成员", "组成", "指标列表")):
        return None
    report, _ = _resolve_report(db, message)
    if report is None:
        return None
    metric_ids, metrics = _report_members(db, report)
    names = [metrics[metric_id] for metric_id in metric_ids if metric_id in metrics]
    if not names:
        answer = f"报表「{report.name}」尚未配置指标，可以说：把逾期率加到{report.name}。"
    else:
        lines = [f"报表「{report.name}」包含 {len(names)} 个指标："]
        lines.extend(f"- {metric.name}（{metric.code}）" for metric in names)
        answer = "\n".join(lines)
    return {
        "intent": "report_view",
        "answer": answer,
        "data": {
            "columns": ["指标", "编码", "单位"],
            "rows": [[metric.name, metric.code, metric.unit] for metric in names],
            "truncated": False,
        },
        "sources": [{"type": "report", "report_id": report.id}],
    }


def _report_answer(db, report: Report, biz_date: str) -> dict:
    snapshot = generate_snapshot(db, report, biz_date, trigger="agent")
    payload = json_loads(snapshot.payload_json, {})
    items = payload.get("items", [])
    ok_items = [item for item in items if item.get("status") == "ok"]
    lines = [
        f"已生成报表「{report.name}」，数据日期 {biz_date}，快照 #{snapshot.id}。",
        f"共 {len(items)} 个指标，成功 {len(ok_items)} 个。",
    ]
    for item in items[:10]:
        raw_decimals = item.get("decimals")
        decimals = int(4 if raw_decimals is None else raw_decimals)
        lines.append(
            f"- {item.get('name')}："
            f"{_format_value(item.get('value'), decimals, item.get('unit', ''))}"
            f"{'（' + item.get('error', '') + '）' if item.get('status') == 'error' else ''}"
        )
    rows = [
        [
            item.get("name"),
            item.get("value"),
            item.get("unit", ""),
            item.get("status", ""),
        ]
        for item in items
    ]
    return {
        "intent": "report",
        "answer": "\n".join(lines),
        "data": {
            "columns": ["指标", "数值", "单位", "状态"],
            "rows": rows,
            "truncated": False,
        },
        "sources": [
            {
                "type": "report_snapshot",
                "snapshot_id": snapshot.id,
                "report_id": report.id,
                "name": report.name,
            }
        ],
    }


def _alert_answer(db, datasource_id: int | None = None) -> dict:
    query = select(AlertEvent).order_by(AlertEvent.created_at.desc()).limit(8)
    if datasource_id is not None:
        query = query.where(
            AlertEvent.rule_id.in_(
                select(AlertRule.id).where(
                    AlertRule.metric_id.in_(
                        select(Metric.id).where(Metric.datasource_id == datasource_id)
                    )
                )
            )
        )
    events = db.execute(query).scalars().all()
    if not events:
        return {
            "intent": "alert",
            "answer": "当前数据库没有告警事件。你可以先在「告警规则」中配置阈值并执行一次检查。",
            "data": None,
            "sources": [],
        }
    rule_ids = {event.rule_id for event in events}
    rules = {
        rule.id: rule.name
        for rule in db.execute(
            select(AlertRule).where(AlertRule.id.in_(rule_ids))
        )
        .scalars()
        .all()
    }
    lines = [f"最近 {len(events)} 条告警："]
    for event in events:
        lines.append(
            f"- [{event.level}] {rules.get(event.rule_id, '规则#' + str(event.rule_id))}："
            f"{event.value}（{event.status}，{event.biz_date}）"
        )
    return {
        "intent": "alert",
        "answer": "\n".join(lines),
        "data": {
            "columns": ["级别", "规则", "数值", "状态", "日期"],
            "rows": [
                [
                    event.level,
                    rules.get(event.rule_id, ""),
                    event.value,
                    event.status,
                    event.biz_date,
                ]
                for event in events
            ],
            "truncated": False,
        },
        "sources": [{"type": "alert_events", "count": len(events)}],
    }


def _llm_sql(question: str, schema_text: str, dialect: str, biz_date: str) -> tuple[str, str]:
    system = (
        "你是金融风控数据分析助手。根据表结构把问题转换成一条只读查询 SQL。"
        f"数据库类型：{dialect}；业务日期：{biz_date}。"
        "只允许单条 SELECT，不允许任何写操作或注释。"
        '只输出 JSON：{"sql": "...", "explanation": "..."}，无法确定时 sql 留空。'
    )
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    response = httpx.post(
        f"{settings.llm_base_url}/chat/completions",
        headers=headers,
        json={
            "model": settings.llm_model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": f"表结构：\n{schema_text}\n\n问题：{question}",
                },
            ],
        },
        timeout=settings.llm_timeout,
        trust_env=False,
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"] or ""
    matched = re.search(r"\{.*\}", content, re.S)
    if not matched:
        raise ValueError("大模型未返回合法 JSON")
    payload = json.loads(matched.group(0))
    sql = (payload.get("sql") or "").strip()
    if not sql:
        raise ValueError("大模型无法生成查询，请换一种问法或先配置指标")
    return sql, (payload.get("explanation") or "").strip()


def _nl2sql_answer(
    db, message: str, biz_date: str, datasource_id: int | None = None
) -> dict | None:
    if not settings.llm_base_url:
        return None

    if datasource_id is not None:
        datasource = db.get(DataSource, datasource_id)
        if datasource is None:
            return {
                "intent": "error",
                "answer": "所选数据库不存在，请重新选择本次会话的数据库。",
                "data": None,
                "sources": [],
            }
        tables = (
            db.execute(
                select(TableMeta)
                .where(TableMeta.datasource_id == datasource_id)
                .order_by(TableMeta.confirmed.desc(), TableMeta.id)
            )
            .scalars()
            .all()
        )
        if not tables:
            return {
                "intent": "nl2sql",
                "answer": (
                    f"数据源「{datasource.name}」尚未同步表结构，"
                    "请先在「数据源」页执行「同步识别」，再回来提问。"
                ),
                "data": None,
                "sources": [],
            }
        tables = tables[:25]
    else:
        tables = (
            db.execute(
                select(TableMeta).order_by(TableMeta.confirmed.desc(), TableMeta.id)
            )
            .scalars()
            .all()
        )
        if not tables:
            return {
                "intent": "nl2sql",
                "answer": "尚未同步任何数据库表。请先在「数据源」中同步并识别表结构，再提问。",
                "data": None,
                "sources": [],
            }
        datasource_id = tables[0].datasource_id
        datasource = db.get(DataSource, datasource_id)
        if datasource is None:
            return None
        tables = [table for table in tables if table.datasource_id == datasource_id][:25]

    lines = []
    for table in tables:
        columns = json_loads(table.columns_json, [])[:15]
        column_text = ", ".join(
            column.get("name", "") for column in columns if isinstance(column, dict)
        )
        lines.append(
            f"- {table.table_name}({column_text}) 主题:{table.theme} "
            f"说明:{table.table_comment or '无'}"
        )
    schema_text = "\n".join(lines)

    try:
        sql, explanation = _llm_sql(message, schema_text, datasource.type, biz_date)
        result = execute_readonly(datasource, sql, max_rows=100)
    except Exception as exc:  # noqa: BLE001
        return {
            "intent": "nl2sql",
            "answer": f"智能查询未成功：{str(exc)[:300]}\n你可以换一种问法，或先用指标配置固化口径。",
            "data": None,
            "sources": [{"type": "nl2sql", "error": str(exc)[:300]}],
        }

    answer = f"已执行只读查询：{explanation or '结果如下'}"
    if result["truncated"]:
        answer += "（结果已截断）"
    return {
        "intent": "nl2sql",
        "answer": answer,
        "data": {
            "columns": result["columns"],
            "rows": result["rows"],
            "truncated": result["truncated"],
        },
        "sources": [
            {
                "type": "nl2sql",
                "sql": result["sql"],
                "datasource": datasource.name,
                "model": settings.llm_model,
            }
        ],
    }


def chat(
    db,
    message: str,
    biz_date: str | None = None,
    datasource_id: int | None = None,
    history=None,
) -> dict:
    message = message.strip()
    datasource = None
    if datasource_id is not None:
        datasource = db.get(DataSource, datasource_id)
        if datasource is None:
            return {
                "intent": "error",
                "answer": "所选数据库不存在，请重新选择本次会话的数据库。",
                "data": None,
                "sources": [],
            }
    resolve_date = parse_biz_date(message, biz_date)

    job_result = _create_job_answer(db, message, datasource_id)
    if job_result is not None:
        return job_result

    edit_result = _report_edit_answer(db, message, datasource_id)
    if edit_result is not None:
        return edit_result

    view_result = _report_view_answer(db, message)
    if view_result is not None:
        return view_result

    reports = db.execute(select(Report)).scalars().all()
    named_report = next((item for item in reports if item.name in message), None)
    wants_report = any(word in message for word in ("生成", "出", "跑"))
    if named_report is not None and wants_report:
        return _report_answer(db, named_report, resolve_date)
    if "报表" in message and wants_report:
        report = reports[0] if len(reports) == 1 else find_report(db, message)
        if report is not None:
            return _report_answer(db, report, resolve_date)

    asks_alert = "告警" in message or "预警" in message
    wants_alert_check = asks_alert and any(
        word in message for word in ("检查", "巡检", "执行", "跑一次", "跑一下")
    )
    if wants_alert_check:
        return _alert_check_answer(db, resolve_date, datasource_id)
    if asks_alert:
        rule_result = _create_rule_answer(db, message, datasource_id)
        if rule_result is not None:
            return rule_result
        action_result = _alert_action_answer(db, message, datasource_id)
        if action_result is not None:
            return action_result
        return _alert_answer(db, datasource_id)

    if "有哪些指标" in message or "指标列表" in message:
        metrics_query = select(Metric)
        if datasource_id is not None:
            metrics_query = metrics_query.where(Metric.datasource_id == datasource_id)
        metrics = db.execute(metrics_query).scalars().all()
        names = "、".join(metric.name for metric in metrics) or "暂无指标"
        return {
            "intent": "help",
            "answer": f"当前指标库共 {len(metrics)} 个指标：{names}",
            "data": None,
            "sources": [],
        }

    if any(word in message for word in ("有哪些表", "表列表", "哪些数据表", "表结构")):
        return _table_list_answer(db, datasource)

    if any(word in message for word in ("对比", "比较", "相比")):
        compare_metrics = find_metrics(db, message, datasource_id)
        if len(compare_metrics) >= 2:
            return _compare_answer(db, compare_metrics, resolve_date)

    if _wants_period_compare(message):
        period_metric = find_metric(db, message, datasource_id)
        if period_metric is None and _is_followup(message):
            period_metric = _followup_metric(db, history, datasource_id)
        if period_metric is not None:
            return _period_compare_answer(
                db,
                period_metric,
                _period_compare_anchor(message, biz_date),
                message,
            )

    if _wants_trend(message):
        trend_metric = find_metric(db, message, datasource_id)
        if trend_metric is None and _is_followup(message):
            trend_metric = _followup_metric(db, history, datasource_id)
        if trend_metric is not None:
            return _trend_answer(db, trend_metric, resolve_date, _trend_days(message))

    if settings.llm_base_url and _wants_breakdown(message):
        breakdown = _nl2sql_answer(db, message, resolve_date, datasource_id)
        if breakdown is not None:
            return breakdown

    metric = find_metric(db, message, datasource_id)
    if metric is not None:
        return _metric_answer(db, metric, resolve_date)

    if _is_followup(message):
        followup_metrics = _followup_metrics(db, history, datasource_id)
        if len(followup_metrics) >= 2:
            return _compare_answer(db, followup_metrics, resolve_date)
        followup = _followup_metric(db, history, datasource_id)
        if followup is not None:
            return _metric_answer(db, followup, resolve_date)

    preview = _table_preview_answer(db, message, datasource, datasource_id)
    if preview is not None:
        return preview

    nl2sql_result = _nl2sql_answer(db, message, resolve_date, datasource_id)
    if nl2sql_result is not None:
        return nl2sql_result

    return {
        "intent": "help",
        "answer": _help_text(db, datasource),
        "data": None,
        "sources": [],
    }
