"""智能问答：规则路由优先，未命中时由大模型做意图分类（混合路由），必要时 NL2SQL。"""
import calendar
import json
import re
from datetime import date, timedelta

import httpx
from sqlalchemy import func, select

from app.config import settings
from app.models import (
    AlertEvent,
    AlertRule,
    AuditLog,
    DataSource,
    Job,
    JobRun,
    Metric,
    MetricValue,
    NotificationChannel,
    Report,
    ReportSnapshot,
    TableMeta,
)
from app.serializers import channel_out
from app.services.alerts import evaluate_rules, threshold_desc
from app.services.connectors import execute_readonly
from app.services.metrics import compute_metric
from app.services.reports import generate_snapshot
from app.services.scheduler import reload_jobs
from app.utils import default_biz_date, json_dumps, json_loads, now, valid_date

_METRIC_ALIASES = {
    "不良率": "不良贷款率",
    "不良占比": "不良贷款率",
    "不良贷款": "不良贷款率",
    "坏账率": "不良贷款率",
    "坏账": "不良贷款率",
    "违约率": "不良贷款率",
    "逾期率": "M1逾期率",
    "不良余额": "不良贷款余额",
    "客户数": "在贷客户数",
    "客户数量": "在贷客户数",
    "多少客户": "在贷客户数",
    "在贷客户": "在贷客户数",
    "户均": "户均借据金额",
    "平均借据": "户均借据金额",
}

_METRIC_NORMALIZATIONS = (
    ("百分比", "率"),
    ("比例", "率"),
    ("比率", "率"),
    ("占比", "率"),
    ("平均每笔", "户均"),
    ("平均每户", "户均"),
    ("笔均", "户均"),
)


def _normalize_metric_text(text: str) -> str:
    normalized = (text or "").replace(" ", "").replace("的", "")
    for source, target in _METRIC_NORMALIZATIONS:
        normalized = normalized.replace(source, target)
    return normalized


_DATE_PATTERNS = (
    r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)",
    r"(?<!\d)(\d{4})/(\d{1,2})/(\d{1,2})(?!\d)",
    r"(?<!\d)(\d{4})\.(\d{1,2})\.(\d{1,2})(?!\d)",
    r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)",
)


def extract_date(text: str) -> str | None:
    for pattern in _DATE_PATTERNS:
        matched = re.search(pattern, text or "")
        if not matched:
            continue
        try:
            return date(
                int(matched.group(1)), int(matched.group(2)), int(matched.group(3))
            ).isoformat()
        except ValueError:
            continue
    return None


def parse_biz_date(text: str, explicit: str | None = None) -> str:
    if explicit:
        return valid_date(explicit)
    found = extract_date(text)
    if found:
        return found
    today = date.today()
    if "昨天" in text:
        return (today - timedelta(days=1)).isoformat()
    if "今天" in text:
        return today.isoformat()
    if "上月" in text:
        return (today.replace(day=1) - timedelta(days=1)).isoformat()
    return default_biz_date()


def _match_metrics(metrics: list[Metric], text: str) -> list[Metric]:
    lowered = text.lower()
    matched = [
        metric for metric in metrics if metric.name in text or metric.code.lower() in lowered
    ]
    matched.sort(key=lambda metric: len(metric.name), reverse=True)
    seen = set()
    result = []
    for metric in matched:
        if metric.id not in seen:
            seen.add(metric.id)
            result.append(metric)
    return result


def find_metrics(
    db, text: str, datasource_id: int | None = None
) -> list[Metric]:
    query = select(Metric)
    if datasource_id is not None:
        query = query.where(Metric.datasource_id == datasource_id)
    metrics = db.execute(query).scalars().all()
    expanded = _normalize_metric_text(text)
    metric_names = {metric.name for metric in metrics}
    for alias, full_name in _METRIC_ALIASES.items():
        if alias in metric_names:
            continue
        if alias == "不良贷款" and (
            "不良贷款率" in expanded or "不良贷款余额" in expanded
        ):
            continue
        if alias in expanded:
            expanded = expanded + full_name
    return _match_metrics(metrics, expanded)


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
        "1. 查询指标：昨天的不良贷款率是多少？\n"
        "2. 多轮追问：那昨天呢？/ 换成上月\n"
        "3. 趋势与对比：不良率最近 7 天趋势 / 近几个月不良率走势 / 不良率环比 / "
        "不良贷款率环比曲线 / 对比不良率和逾期率\n"
        "4. 指标与口径：有哪些指标？/ 不良贷款率的定义是什么？\n"
        "5. 报表：生成风控日报 / 把逾期率加到风控日报 / 有哪些报表 / 最近的生成记录\n"
        "6. 告警：最近有哪些告警？/ 未处置告警统计 / 执行告警巡检 / 确认最新告警\n"
        "7. 告警规则：有哪些告警规则？/ 不良率超过 10% 就告警 / 停用不良率超阈值规则\n"
        "8. 定时任务：每天 8 点生成风控日报 / 有哪些定时任务 / 停用测试日报任务 / 最近执行记录\n"
        "9. 数据与系统：有哪些表？/ 借据表有哪些字段？/ 看借据表前 10 行\n"
        "10. 运行信息：有哪些数据源？/ 有哪些通知渠道？/ 系统运行状态 / 最近操作记录\n"
        "11. 配置大模型后，规则未命中的问题会先做意图分类：高置信度自动处理，"
        "低置信度反问你一句；确实需要查库时才会生成只读 SQL。\n"
        "12. 月度环比曲线依赖指标历史快照；历史不足时可执行 "
        "python scripts/seed_history.py --datasource <数据源名称> 回补。\n\n"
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
    found = extract_date(message)
    if found:
        return found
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


_CURVE_MARKERS = ("曲线", "走势", "折线", "趋势图")


def _wants_period_curve(message: str) -> bool:
    if "环比趋势" in message:
        return True
    return "环比" in message and any(
        word in message for word in _CURVE_MARKERS
    )


def _curve_months(message: str, default: int = 7) -> int:
    matched = re.search(r"(\d{1,2})\s*个?月", message)
    if matched:
        return max(2, min(24, int(matched.group(1))))
    if "几个月" in message:
        return 3
    if "半年" in message:
        return 7
    if "一年" in message:
        return 13
    return default


def _first_of_month(anchor: date, back: int) -> date:
    year, month = anchor.year, anchor.month
    month -= back
    while month <= 0:
        month += 12
        year -= 1
    return date(year, month, 1)


def _monthly_points(
    db, metric: Metric, anchor_date: str, months_back: int = 7
) -> list[tuple[str, float]]:
    anchor = date.fromisoformat(anchor_date)
    start = _first_of_month(anchor, months_back - 1).isoformat()
    rows = (
        db.execute(
            select(MetricValue)
            .where(
                MetricValue.metric_id == metric.id,
                MetricValue.biz_date >= start,
                MetricValue.biz_date <= anchor_date,
            )
            .order_by(MetricValue.biz_date)
        )
        .scalars()
        .all()
    )
    by_month: dict[str, tuple[str, float]] = {}
    for row in rows:
        if row.value is None:
            continue
        key = row.biz_date[:7]
        existing = by_month.get(key)
        if existing is None or row.biz_date >= existing[0]:
            by_month[key] = (row.biz_date, row.value)
    latest_value, _, _ = _metric_value_on(db, metric, anchor_date)
    if latest_value is not None:
        key = anchor_date[:7]
        existing = by_month.get(key)
        if existing is None or anchor_date >= existing[0]:
            by_month[key] = (anchor_date, latest_value)
    ordered = sorted(by_month.items())[-months_back:]
    return [(key, value) for key, (_biz_date, value) in ordered]


def _period_curve_answer(
    db, metric: Metric, anchor_date: str, months_back: int = 7
) -> dict:
    points = _monthly_points(db, metric, anchor_date, months_back)
    unit = metric.unit or ""
    suffix = f" {unit}" if unit else ""
    decimals = metric.decimals
    is_rate = unit == "%"
    fmt = lambda value: f"{value:,.{decimals}f}{suffix}"  # noqa: E731

    if len(points) < 2:
        return {
            "intent": "period_curve",
            "answer": (
                f"{metric.name}按月历史快照不足（当前 {len(points)} 个数据点），"
                "至少需要 2 个月才能计算环比曲线。可先执行 "
                f"python scripts/seed_history.py --datasource <数据源名称> 回补，"
                "或分别在每月查询一次指标后重试。"
            ),
            "data": None,
            "sources": [
                {
                    "type": "metric_month_curve",
                    "metric_id": metric.id,
                    "name": metric.name,
                    "points": [
                        {"month": month, "value": value}
                        for month, value in points
                    ],
                }
            ],
        }

    rows = []
    chart_points = []
    pct_values = []
    for index, (month, value) in enumerate(points):
        if index == 0:
            rows.append([month, fmt(value), "—", "—"])
            continue
        previous = points[index - 1][1]
        diff = value - previous
        pct = diff / abs(previous) * 100 if previous else None
        diff_text = (
            f"{diff:+,.{decimals}f}"
            if is_rate
            else f"{diff:+,.{decimals}f}{suffix}"
        )
        rows.append(
            [
                month,
                fmt(value),
                diff_text,
                f"{pct:+.2f}%" if pct is not None else "—",
            ]
        )
        if pct is not None:
            pct_values.append(pct)
            chart_points.append(
                {"label": month, "value": round(pct, 4)}
            )

    latest_month, latest_value = points[-1]
    prev_month, prev_value = points[-2]
    diff = latest_value - prev_value
    pct = diff / abs(prev_value) * 100 if prev_value else None
    if diff == 0:
        change_text = "环比持平"
    else:
        diff_text = (
            f"{abs(diff):,.{decimals}f} 个百分点"
            if is_rate
            else f"{abs(diff):,.{decimals}f}{suffix}"
        )
        change_text = f"环比{'上升' if diff > 0 else '下降'} {diff_text}"
        if pct is not None:
            change_text += f"（{pct:+.2f}%）"
    answer = (
        f"{metric.name}最近 {len(points)} 个月：{latest_month} "
        f"{fmt(latest_value)}，{change_text}。"
    )
    if metric.direction != "none" and diff != 0:
        improving = (
            metric.direction == "up_is_good" and diff > 0
        ) or (metric.direction == "down_is_good" and diff < 0)
        answer += "风险方向：向好。" if improving else "风险方向：转弱，请关注。"
    if pct_values:
        answer += (
            f"\n近 {len(pct_values)} 个环比点幅度在 "
            f"{min(pct_values):+.2f}% ~ {max(pct_values):+.2f}% 之间。"
        )

    data = {
        "columns": [
            "月份",
            f"{metric.name}{suffix}",
            "环比变化（百分点）" if is_rate else "环比变化",
            "环比幅度",
        ],
        "rows": rows,
        "truncated": False,
    }
    if len(chart_points) >= 2:
        data["chart"] = {
            "type": "line",
            "title": f"{metric.name} · 月度环比幅度",
            "unit": "%",
            "zero": True,
            "points": chart_points,
        }
    return {
        "intent": "period_curve",
        "answer": answer,
        "data": data,
        "sources": [
            {
                "type": "metric_month_curve",
                "metric_id": metric.id,
                "name": metric.name,
                "months": len(points),
                "points": [
                    {"month": month, "value": value}
                    for month, value in points
                ],
            }
        ],
    }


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


_TREND_MONTH_TOKENS = {"几": 3, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6}


def _trend_months(message: str) -> int | None:
    matched = re.search(
        r"(?:最近|近|这)\s*(\d{1,2}|几|两|三|四|五|六)\s*个?\s*月", message or ""
    )
    if matched:
        token = matched.group(1)
        months = int(token) if token.isdigit() else _TREND_MONTH_TOKENS.get(token, 0)
        return months if 2 <= months <= 24 else None
    if re.search(r"(?:最近|近|这)\s*半年", message or ""):
        return 6
    if re.search(r"(?:最近|近|这)\s*一年", message or ""):
        return 12
    return None


def _wants_trend(message: str) -> bool:
    if _trend_months(message):
        return True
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
    month_matched = re.search(r"(?:最近|近)\s*(\d{1,2})\s*个?月", message)
    if matched:
        days = int(matched.group(1))
    elif month_matched:
        days = int(month_matched.group(1)) * 30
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

_AVG_METRIC_PATTERNS = r"平均(每笔|每户|单笔)|笔均|户均"


def _wants_breakdown(message: str) -> bool:
    """分组/排序类分析问题应交给 NL2SQL，避免被单指标口径拦截。"""
    if re.search(_AVG_METRIC_PATTERNS, message or ""):
        return False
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
            **(
                {
                    "chart": {
                        "type": "line",
                        "title": f"{metric.name} · 近 {days} 天",
                        "unit": unit,
                        "points": [
                            {"label": day, "value": value}
                            for day, value in valid
                        ],
                    }
                }
                if len(valid) >= 2
                else {}
            ),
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


def _monthly_trend_answer(db, metric: Metric, anchor_date: str, months: int) -> dict:
    points = _monthly_points(db, metric, anchor_date, months)
    unit = metric.unit or ""
    suffix = f" {unit}" if unit else ""
    decimals = metric.decimals
    is_rate = unit == "%"
    fmt = lambda value: f"{value:,.{decimals}f}{suffix}"  # noqa: E731

    if len(points) < 2:
        return {
            "intent": "trend",
            "answer": (
                f"{metric.name}按月历史快照不足（当前 {len(points)} 个数据点），"
                "至少需要 2 个月才能看月度走势。可先执行 "
                f"python scripts/seed_history.py --datasource <数据源名称> 回补，"
                "或分别在每月查询一次指标后重试。"
            ),
            "data": None,
            "sources": [
                {
                    "type": "metric_month_trend",
                    "metric_id": metric.id,
                    "name": metric.name,
                    "points": [
                        {"month": month, "value": value}
                        for month, value in points
                    ],
                }
            ],
        }

    rows = []
    for index, (month, value) in enumerate(points):
        if index == 0:
            rows.append([month, fmt(value), "—", "—"])
            continue
        previous = points[index - 1][1]
        diff = value - previous
        pct = diff / abs(previous) * 100 if previous else None
        diff_text = (
            f"{diff:+,.{decimals}f}"
            if is_rate
            else f"{diff:+,.{decimals}f}{suffix}"
        )
        rows.append(
            [
                month,
                fmt(value),
                diff_text,
                f"{pct:+.2f}%" if pct is not None else "—",
            ]
        )

    first_month, first_value = points[0]
    latest_month, latest_value = points[-1]
    best = max(points, key=lambda item: item[1])
    worst = min(points, key=lambda item: item[1])
    total = latest_value - first_value
    answer = (
        f"{metric.name}近 {len(points)} 个月（{first_month} ~ {latest_month}）："
        f"最新 {fmt(latest_value)}，"
        f"最高 {fmt(best[1])}（{best[0]}），"
        f"最低 {fmt(worst[1])}（{worst[0]}）。\n"
        f"累计变化 {total:+,.{decimals}f}"
        f"{' 个百分点' if is_rate else suffix}。"
    )
    if metric.direction != "none" and round(total, decimals) != 0:
        improving = (
            (metric.direction == "up_is_good" and total > 0)
            or (metric.direction == "down_is_good" and total < 0)
        )
        answer += "风险方向：向好。" if improving else "风险方向：转弱，请关注。"
    return {
        "intent": "trend",
        "answer": answer,
        "data": {
            "columns": [
                "月份",
                f"{metric.name}{suffix}",
                "环比变化（百分点）" if is_rate else "环比变化",
                "环比幅度",
            ],
            "rows": rows,
            "truncated": False,
            "chart": {
                "type": "line",
                "title": f"{metric.name} · 近 {len(points)} 个月",
                "unit": unit,
                "points": [
                    {"label": month, "value": value} for month, value in points
                ],
            },
        },
        "sources": [
            {
                "type": "metric_month_trend",
                "metric_id": metric.id,
                "name": metric.name,
                "months": len(points),
                "points": [
                    {"month": month, "value": value} for month, value in points
                ],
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


_STATUS_TEXT = {"firing": "触发中", "acknowledged": "已确认", "closed": "已关闭"}
_JOB_TYPE_TEXT = {
    "report": "生成报表",
    "alert_check": "告警巡检",
    "metadata_sync": "同步表结构",
}
_CHANNEL_TYPE_TEXT = {"email": "邮件", "wecom": "企业微信", "wechat": "公众号"}
_DIRECTION_TEXT = {
    "down_is_good": "越低越好",
    "up_is_good": "越高越好",
    "none": "中性",
}

INTENT_CATALOG = [
    {"name": "metric", "label": "指标查询", "kind": "查询", "examples": ["昨天的不良贷款率是多少？", "那昨天呢？"]},
    {"name": "metric_list", "label": "指标列表", "kind": "查询", "examples": ["有哪些指标？"]},
    {"name": "metric_explain", "label": "指标口径", "kind": "查询", "examples": ["不良贷款率的定义是什么？"]},
    {"name": "trend", "label": "趋势分析", "kind": "查询", "examples": ["不良率最近 7 天趋势"]},
    {"name": "period_compare", "label": "环比/同比", "kind": "查询", "examples": ["不良贷款率环比", "M1逾期率同比"]},
    {"name": "period_curve", "label": "环比曲线", "kind": "查询", "examples": ["不良贷款率环比曲线", "M1逾期率环比走势"]},
    {"name": "compare", "label": "多指标对比", "kind": "查询", "examples": ["对比不良贷款率和M1逾期率"]},
    {"name": "report", "label": "生成报表", "kind": "操作", "examples": ["生成风控日报"]},
    {"name": "report_list", "label": "报表列表", "kind": "查询", "examples": ["有哪些报表？"]},
    {"name": "report_view", "label": "报表指标", "kind": "查询", "examples": ["风控日报包含哪些指标？"]},
    {"name": "report_edit", "label": "调整报表", "kind": "操作", "examples": ["把逾期率加到风控日报"]},
    {"name": "report_history", "label": "报表快照", "kind": "查询", "examples": ["风控日报最近生成记录"]},
    {"name": "alert", "label": "告警事件", "kind": "查询", "examples": ["最近有哪些告警？"]},
    {"name": "alert_stats", "label": "告警统计", "kind": "查询", "examples": ["还有几条未处置告警？"]},
    {"name": "alert_check", "label": "告警巡检", "kind": "操作", "examples": ["执行告警巡检"]},
    {"name": "alert_rule", "label": "新建告警规则", "kind": "操作", "examples": ["不良率超过 10% 就告警"]},
    {"name": "alert_rule_list", "label": "告警规则列表", "kind": "查询", "examples": ["有哪些告警规则？"]},
    {"name": "alert_rule_manage", "label": "启停告警规则", "kind": "操作", "examples": ["停用不良率超阈值规则"]},
    {"name": "alert_action", "label": "告警处置", "kind": "操作", "examples": ["确认最新告警"]},
    {"name": "job", "label": "新建定时任务", "kind": "操作", "examples": ["每天 8 点生成风控日报"]},
    {"name": "job_list", "label": "任务列表", "kind": "查询", "examples": ["有哪些定时任务？"]},
    {"name": "job_runs", "label": "任务执行记录", "kind": "查询", "examples": ["最近任务执行情况"]},
    {"name": "job_manage", "label": "启停定时任务", "kind": "操作", "examples": ["停用测试日报任务"]},
    {"name": "table", "label": "数据预览", "kind": "查询", "examples": ["看借据表前 5 行"]},
    {"name": "table_schema", "label": "表结构", "kind": "查询", "examples": ["借据表有哪些字段？"]},
    {"name": "meta", "label": "数据表列表", "kind": "查询", "examples": ["有哪些表？"]},
    {"name": "datasource", "label": "数据源列表", "kind": "查询", "examples": ["有哪些数据源？"]},
    {"name": "channel", "label": "通知渠道", "kind": "查询", "examples": ["有哪些通知渠道？"]},
    {"name": "system", "label": "系统概况", "kind": "查询", "examples": ["系统运行状态"]},
    {"name": "audit", "label": "操作日志", "kind": "查询", "examples": ["最近操作记录"]},
    {"name": "nl2sql", "label": "智能查询", "kind": "查询", "examples": ["各城市客户数排名"]},
    {"name": "chitchat", "label": "问候", "kind": "其他", "examples": ["你好"]},
    {"name": "help", "label": "使用帮助", "kind": "其他", "examples": ["你能做什么？"]},
    {"name": "clarify", "label": "澄清反问", "kind": "其他", "examples": ["帮我看看那个数据咋样"]},
]

_ROUTE_CONFIDENCE = 0.7
_ROUTE_ALLOWED_INTENTS = frozenset(
    {
        "metric",
        "metric_explain",
        "metric_list",
        "trend",
        "period_compare",
        "period_curve",
        "compare",
        "report",
        "report_list",
        "report_view",
        "report_history",
        "alert",
        "alert_stats",
        "alert_check",
        "alert_rule_list",
        "job_list",
        "job_runs",
        "table",
        "table_schema",
        "meta",
        "datasource",
        "channel",
        "system",
        "audit",
        "nl2sql",
        "chitchat",
        "help",
    }
)
_ROUTE_EXAMPLES = (
    "昨天的不良贷款率是多少？",
    "不良贷款率环比曲线",
    "有哪些告警规则？",
    "生成风控日报",
)


def _parse_llm_json(content: str) -> dict:
    text = (content or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        matched = re.search(r"\{.*\}", text, re.S)
        if not matched:
            raise ValueError("大模型未返回合法 JSON")
        payload = json.loads(matched.group(0))
    if not isinstance(payload, dict):
        raise ValueError("大模型返回的 JSON 不是对象")
    return payload


def _route_confidence(spec: dict) -> float:
    try:
        return float((spec or {}).get("confidence") or 0)
    except (TypeError, ValueError):
        return 0.0


_DATE_CLUES = (
    "截止",
    "截至",
    "为止",
    "之前",
    "以前",
    "底",
    "初",
    "末",
    "季",
    "去年",
    "前年",
    "上上",
    "前天",
    "本周",
    "上周",
    "上个月",
)


def _needs_llm_date(message: str, explicit: str | None = None) -> bool:
    if explicit or not settings.llm_base_url:
        return False
    if extract_date(message):
        return False
    if any(word in message for word in ("今天", "昨天", "上月")):
        return False
    return any(word in message for word in _DATE_CLUES)


def _llm_biz_date(message: str) -> str | None:
    system = (
        "你是日期归一化助手。根据今天的日期，把用户问题里的中文时间表达"
        "解析为用户想查询数据截至的业务日期。\n"
        "理解“上季度末、去年底、上上个月、上周五、前天、月初”等相对表达；"
        "没有时间表达时 biz_date 留空。\n"
        '只输出 JSON：{"biz_date": "YYYY-MM-DD 或空串"}'
    )
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    try:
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
                        "content": f"今天：{date.today().isoformat()}\n问题：{message}",
                    },
                ],
            },
            timeout=min(settings.llm_timeout, 20),
            trust_env=False,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"] or ""
        payload = _parse_llm_json(content)
    except Exception:  # noqa: BLE001
        return None
    value = str(payload.get("biz_date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _llm_route_spec(
    db,
    message: str,
    biz_date: str,
    datasource_id: int | None,
    history=None,
) -> dict:
    metric_query = select(Metric)
    if datasource_id is not None:
        metric_query = metric_query.where(Metric.datasource_id == datasource_id)
    metrics = db.execute(metric_query).scalars().all()
    reports = db.execute(select(Report).order_by(Report.id)).scalars().all()
    tables = _sync_tables(db, datasource_id)

    metric_text = "、".join(f"{metric.name}({metric.code})" for metric in metrics) or "无"
    report_text = "、".join(report.name for report in reports) or "无"
    table_text = (
        "、".join(
            f"{table.table_name}（{table.table_comment or table.theme or '无说明'}）"
            for table in tables[:20]
        )
        or "无"
    )
    intent_lines = [
        f"- {item['name']}（{item['label']}）：{item['examples'][0]}"
        for item in INTENT_CATALOG
        if item["name"] in _ROUTE_ALLOWED_INTENTS
    ]
    history_lines = []
    for turn in (history or [])[-6:]:
        role = turn.get("role") if isinstance(turn, dict) else getattr(turn, "role", "")
        content = (
            turn.get("content") if isinstance(turn, dict) else getattr(turn, "content", "")
        ) or ""
        if role in ("user", "assistant") and content:
            history_lines.append(
                f"{'用户' if role == 'user' else '助手'}：{str(content)[:120]}"
            )
    system = (
        "你是金融风控报表智能体的意图路由器，只做意图分类和实体抽取，"
        "不要回答用户问题，也不要生成 SQL。\n"
        "可选意图及示例：\n"
        + "\n".join(intent_lines)
        + "\n其他情况：用户想新建/修改/删除/启停配置，或执行生成报表、告警巡检、"
        "新建定时任务等操作时，intent 填 action；完全无法判断时 intent 填 unknown。\n"
        "实体要求：metric/metrics 必须归一化到「可用指标」里的标准名称；"
        "用户用口语、近义或错别字说法时，选语义最接近的标准指标名。\n"
        "输出要求：只输出一个 JSON 对象，不要 Markdown 代码块、不要解释。字段：\n"
        '{"intent": "意图名或 action/unknown", "confidence": 0 到 1 的小数, '
        '"metric": "单个指标名或空串", "metrics": ["需要对比的指标名"], '
        '"report": "报表名或空串", "table": "表名或空串", '
        '"period": "环比/同比/上月/上周/最近7天/6个月等时间口径或空串", '
        '"rows": 预览行数（数字，可省略）, "clarification": "不确定时给用户的简短追问"}'
    )
    user = (
        f"可用指标：{metric_text}\n可用报表：{report_text}\n可用数据表：{table_text}\n"
        + ("最近对话：\n" + "\n".join(history_lines) + "\n" if history_lines else "")
        + f"业务日期：{biz_date}\n用户问题：{message}"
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
                {"role": "user", "content": user},
            ],
        },
        timeout=min(settings.llm_timeout, 30),
        trust_env=False,
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"] or ""
    return _parse_llm_json(content)


def _route_metric_by_name(
    db, name: str, datasource_id: int | None
) -> Metric | None:
    name = (name or "").strip()
    if not name:
        return None
    query = select(Metric)
    if datasource_id is not None:
        query = query.where(Metric.datasource_id == datasource_id)
    metrics = db.execute(query).scalars().all()
    lowered = name.lower()
    for metric in metrics:
        if metric.name == name or metric.code.lower() == lowered:
            return metric
    return find_metric(db, name, datasource_id)


def _route_metric(
    db, spec, message: str, datasource_id: int | None, history=None
) -> Metric | None:
    metric = _route_metric_by_name(
        db, str((spec or {}).get("metric") or ""), datasource_id
    )
    if metric is None:
        metric = find_metric(db, message, datasource_id)
    if metric is None and history:
        metric = _followup_metric(db, history, datasource_id)
    return metric


def _route_metrics(db, spec, message: str, datasource_id: int | None) -> list[Metric]:
    names = (spec or {}).get("metrics") or []
    if isinstance(names, str):
        names = [names]
    resolved: list[Metric] = []
    for name in names:
        metric = _route_metric_by_name(db, str(name), datasource_id)
        if metric is not None and all(metric.id != item.id for item in resolved):
            resolved.append(metric)
    if len(resolved) < 2:
        fallback = find_metrics(db, message, datasource_id)
        if len(fallback) >= 2:
            return fallback
    return resolved


def _route_report(db, spec, message: str) -> Report | None:
    name = str((spec or {}).get("report") or "").strip()
    reports = db.execute(select(Report).order_by(Report.id)).scalars().all()
    if name:
        for report in reports:
            if report.name == name:
                return report
        for report in reports:
            if report.name in name or name in report.name:
                return report
    for report in reports:
        if report.name in message:
            return report
    return reports[0] if len(reports) == 1 else None


def _route_table(db, spec, message: str, datasource_id: int | None) -> TableMeta | None:
    name = str((spec or {}).get("table") or "").strip().lower()
    tables = _sync_tables(db, datasource_id)
    if name:
        for table in tables:
            table_name = (table.table_name or "").lower()
            if table_name and (table_name == name or table_name in name):
                return table
    lowered = (message or "").lower()
    for table in sorted(tables, key=lambda item: len(item.table_name), reverse=True):
        if table.table_name and table.table_name.lower() in lowered:
            return table
    for table in tables:
        comment = (table.table_comment or "").replace("表", "").strip()
        if comment and comment in message:
            return table
    for table in tables:
        if table.theme and table.theme != "其他" and table.theme in message:
            return table
    return None


def _clarify_reply(spec: dict | None, reason: str | None = None) -> dict:
    spec = spec or {}
    clarification = str(spec.get("clarification") or "").strip()
    if clarification:
        head = f"我还不能确定你的意思：{clarification}"
    elif reason:
        head = f"我还不能确定你的意思（{reason}）。"
    else:
        head = "我还不能确定你的意思。"
    answer = head + "\n可以试试：" + "；".join(_ROUTE_EXAMPLES) + "。"
    if spec:
        source = {
            "type": "intent_route",
            "by": "llm",
            "intent": str(spec.get("intent") or "unknown"),
            "confidence": round(_route_confidence(spec), 2),
            "clarify": True,
        }
    else:
        source = {"type": "intent_route", "error": reason or "router_unavailable"}
    return {"intent": "clarify", "answer": answer, "data": None, "sources": [source]}


def _route_period_text(spec, message: str) -> str:
    period = str((spec or {}).get("period") or "")
    for word in ("同比", "上月", "上周", "环比"):
        if word in period:
            return word
    for word in ("同比", "上月", "上周", "环比"):
        if word in message:
            return word
    return "环比"


def _route_trend_days(spec, message: str) -> int:
    period = str((spec or {}).get("period") or "")
    matched = re.search(r"(\d{1,2})\s*个?月", period)
    if matched:
        return max(2, min(int(matched.group(1)) * 30, 30))
    if "半年" in period or "一年" in period:
        return 30
    return _trend_days(message + " " + period)


def _route_dispatch(
    db,
    spec,
    message: str,
    resolve_date: str,
    biz_date: str | None,
    datasource_id: int | None,
    datasource: DataSource | None,
    history=None,
) -> dict:
    intent = str((spec or {}).get("intent") or "").strip().lower()
    confidence = _route_confidence(spec)
    if intent == "action":
        return _clarify_reply(
            spec,
            "这是操作类请求，我没有直接执行；请用更明确的指令，例如："
            "停用测试日报任务、删除不良率超阈值规则",
        )
    if intent not in _ROUTE_ALLOWED_INTENTS:
        return _clarify_reply(spec, "这是未支持的意图，请用更明确的指令")
    if confidence < _ROUTE_CONFIDENCE:
        return _clarify_reply(spec)

    result = None
    period_hint = str((spec or {}).get("period") or "")
    if intent in ("metric", "metric_explain", "trend", "period_compare", "period_curve"):
        metric = _route_metric(db, spec, message, datasource_id, history)
        if metric is None:
            return _clarify_reply(spec, "没找到对应指标")
        if intent == "metric_explain":
            result = _metric_explain_answer(metric)
        elif intent == "trend":
            months = _trend_months(message + " 近" + period_hint)
            if months:
                result = _monthly_trend_answer(
                    db, metric, _period_compare_anchor(message, biz_date), months
                )
            else:
                result = _trend_answer(
                    db, metric, resolve_date, _route_trend_days(spec, message)
                )
        elif intent == "period_compare":
            result = _period_compare_answer(
                db,
                metric,
                _period_compare_anchor(message, biz_date),
                f"{metric.name} {_route_period_text(spec, message)}",
            )
        elif intent == "period_curve":
            result = _period_curve_answer(
                db,
                metric,
                _period_compare_anchor(message, biz_date),
                _curve_months(message + " " + period_hint),
            )
        else:
            result = _metric_answer(db, metric, resolve_date)
    elif intent == "compare":
        metrics = _route_metrics(db, spec, message, datasource_id)
        if len(metrics) < 2:
            return _clarify_reply(spec, "对比至少需要两个指标")
        result = _compare_answer(db, metrics, resolve_date)
    elif intent == "report":
        report = _route_report(db, spec, message)
        if report is None:
            return _clarify_reply(spec, "没找到指定报表")
        wants_generate = any(
            word in message for word in ("生成", "出", "跑", "来一份", "执行")
        )
        if not wants_generate and report.name not in message:
            return _clarify_reply(spec, "要生成哪份报表？")
        result = _report_answer(db, report, resolve_date)
    elif intent == "report_list":
        result = _report_list_answer(db, "有哪些报表")
    elif intent == "report_view":
        report = _route_report(db, spec, message)
        if report is None:
            return _clarify_reply(spec, "没找到指定报表")
        result = _report_view_answer(db, f"{report.name}包含哪些指标")
    elif intent == "report_history":
        report = _route_report(db, spec, message)
        if report is None:
            result = _report_history_answer(db, "报表生成记录")
        else:
            result = _report_history_answer(db, f"{report.name}最近生成记录")
    elif intent == "alert":
        result = _alert_answer(db, datasource_id)
    elif intent == "alert_stats":
        period = next(
            (word for word in ("今天", "今日", "本周", "本月") if word in message), ""
        )
        result = _alert_stats_answer(db, "告警统计" + period, datasource_id)
    elif intent == "alert_check":
        result = _alert_check_answer(db, resolve_date, datasource_id)
    elif intent == "alert_rule_list":
        result = _alert_rule_list_answer(db, "查看告警规则列表", datasource_id)
    elif intent == "job_list":
        result = _job_list_answer(db, "有哪些定时任务")
    elif intent == "job_runs":
        result = _job_runs_answer(db, "最近任务执行记录")
    elif intent == "table":
        table = _route_table(db, spec, message, datasource_id)
        if table is None:
            return _clarify_reply(spec, "没找到指定数据表")
        try:
            rows = max(1, min(int((spec or {}).get("rows")), 50))
        except (TypeError, ValueError):
            rows = 10
        result = _table_preview_answer(
            db, f"查看 {table.table_name} 表前 {rows} 行", datasource, datasource_id
        )
    elif intent == "table_schema":
        table = _route_table(db, spec, message, datasource_id)
        if table is None:
            return _clarify_reply(spec, "没找到指定数据表")
        result = _table_schema_answer(db, f"{table.table_name} 有哪些字段", datasource)
    elif intent == "meta":
        result = _table_list_answer(db, datasource)
    elif intent == "datasource":
        result = _datasource_list_answer(db, "有哪些数据源")
    elif intent == "channel":
        result = _channel_list_answer(db, "有哪些通知渠道")
    elif intent == "system":
        result = _system_status_answer(db, "系统运行状态")
    elif intent == "audit":
        result = _audit_list_answer(db, "最近操作记录")
    elif intent == "nl2sql":
        result = _nl2sql_answer(db, message, resolve_date, datasource_id)
    elif intent in ("chitchat", "help"):
        result = _chitchat_answer(message) or {
            "intent": "help",
            "answer": _help_text(db, datasource),
            "data": None,
            "sources": [],
        }

    if result is None:
        return _clarify_reply(spec, "没有匹配到可执行的查询")
    result.setdefault("sources", [])
    result["sources"].append(
        {
            "type": "intent_route",
            "by": "llm",
            "intent": intent,
            "confidence": round(confidence, 2),
            "model": settings.llm_model,
        }
    )
    return result


def _llm_route_answer(
    db,
    message: str,
    resolve_date: str,
    biz_date: str | None,
    datasource_id: int | None,
    datasource: DataSource | None,
    history=None,
) -> dict | None:
    if not settings.llm_base_url:
        return None
    try:
        spec = _llm_route_spec(db, message, resolve_date, datasource_id, history)
    except Exception as exc:  # noqa: BLE001
        return _clarify_reply(None, f"智能路由暂不可用：{str(exc)[:120]}")
    return _route_dispatch(
        db,
        spec,
        message,
        resolve_date,
        biz_date,
        datasource_id,
        datasource,
        history,
    )


def _table_reply(
    intent: str,
    answer: str,
    columns: list[str],
    rows: list[list],
    sources: list[dict] | None = None,
    truncated: bool = False,
) -> dict:
    return {
        "intent": intent,
        "answer": answer,
        "data": {"columns": columns, "rows": rows, "truncated": truncated},
        "sources": sources or [],
    }


def _looks_like_question(text: str) -> bool:
    stripped = text.strip()
    if stripped.endswith(("？", "?")):
        return True
    return any(
        word in stripped
        for word in ("吗", "怎么", "如何", "为什么", "哪些", "多少", "是否", "有没有")
    )


def _metric_list_answer(db, datasource_id: int | None = None) -> dict:
    query = select(Metric).order_by(Metric.id)
    if datasource_id is not None:
        query = query.where(Metric.datasource_id == datasource_id)
    metrics = db.execute(query).scalars().all()
    if not metrics:
        return _table_reply(
            "metric_list", "当前数据库还没有指标，请先在「指标配置」中创建。", ["指标"], []
        )
    rows = [
        [
            metric.name,
            metric.code,
            metric.category,
            metric.unit or "—",
            _DIRECTION_TEXT.get(metric.direction, metric.direction),
        ]
        for metric in metrics
    ]
    names = "、".join(metric.name for metric in metrics)
    return _table_reply(
        "metric_list",
        f"当前共 {len(metrics)} 个指标：{names}。",
        ["指标", "编码", "分类", "单位", "方向"],
        rows,
        [{"type": "metric", "count": len(metrics)}],
    )


def _metric_explain_answer(metric: Metric) -> dict:
    direction = _DIRECTION_TEXT.get(metric.direction, metric.direction)
    description = metric.description or "暂无口径说明"
    answer = (
        f"「{metric.name}」口径：{description}\n"
        f"编码 {metric.code}｜分类 {metric.category}｜单位 {metric.unit or '—'}｜"
        f"精度 {metric.decimals} 位｜方向 {direction}。\n"
        f"SQL 模板：{metric.sql_template.strip()}"
    )
    rows = [
        ["口径说明", description],
        ["编码", metric.code],
        ["分类", metric.category],
        ["单位", metric.unit or "—"],
        ["取值方向", direction],
    ]
    return _table_reply(
        "metric_explain",
        answer,
        ["项目", "内容"],
        rows,
        [{"type": "metric", "metric_id": metric.id}],
    )


def _report_list_answer(db, message: str) -> dict | None:
    if not any(
        word in message for word in ("有哪些报表", "报表列表", "报表清单", "几个报表")
    ):
        return None
    reports = db.execute(select(Report).order_by(Report.id)).scalars().all()
    if not reports:
        return _table_reply("report_list", "当前还没有报表。", ["报表"], [])
    rows = []
    for report in reports:
        metric_count = len(json_loads(report.metric_ids_json, []))
        latest = (
            db.execute(
                select(ReportSnapshot)
                .where(ReportSnapshot.report_id == report.id)
                .order_by(ReportSnapshot.created_at.desc())
                .limit(1)
            )
            .scalar_one_or_none()
        )
        rows.append(
            [report.name, metric_count, latest.biz_date if latest else "未生成"]
        )
    return _table_reply(
        "report_list",
        f"当前共 {len(reports)} 个报表。",
        ["报表", "指标数", "最新快照"],
        rows,
        [{"type": "report", "count": len(reports)}],
    )


def _report_history_answer(db, message: str) -> dict | None:
    if not any(
        word in message
        for word in ("快照", "历史报表", "报表历史", "生成记录", "最近生成")
    ):
        return None
    reports = db.execute(select(Report)).scalars().all()
    report = next((item for item in reports if item.name in message), None)
    if report is None and len(reports) == 1:
        report = reports[0]
    if report is None:
        return _table_reply(
            "report_history",
            "请指定报表名称，例如：风控日报最近生成记录。",
            ["报表"],
            [[item.name] for item in reports],
        )
    snapshots = (
        db.execute(
            select(ReportSnapshot)
            .where(ReportSnapshot.report_id == report.id)
            .order_by(ReportSnapshot.created_at.desc())
            .limit(10)
        )
        .scalars()
        .all()
    )
    if not snapshots:
        return _table_reply(
            "report_history", f"报表「{report.name}」还没有生成过快照。", ["报表"], []
        )
    rows = []
    for snapshot in snapshots:
        payload = json_loads(snapshot.payload_json, {})
        metric_count = len(payload.get("metrics") or [])
        rows.append(
            [
                snapshot.id,
                snapshot.biz_date,
                snapshot.trigger,
                snapshot.created_at.strftime("%Y-%m-%d %H:%M"),
                metric_count,
            ]
        )
    return _table_reply(
        "report_history",
        f"报表「{report.name}」最近 {len(snapshots)} 次快照：",
        ["快照ID", "数据日期", "触发方式", "生成时间", "指标数"],
        rows,
        [{"type": "report_snapshot", "report_id": report.id}],
    )


def _alert_rule_list_answer(
    db, message: str, datasource_id: int | None
) -> dict | None:
    if "规则" not in message and "阈值" not in message:
        return None
    if not any(
        word in message
        for word in ("有哪些", "列表", "清单", "查看", "显示", "看看", "几个")
    ):
        return None
    rules = db.execute(select(AlertRule).order_by(AlertRule.id)).scalars().all()
    metric_ids = {rule.metric_id for rule in rules}
    metrics = {
        metric.id: metric
        for metric in db.execute(
            select(Metric).where(Metric.id.in_(metric_ids))
        )
        .scalars()
        .all()
    }
    if datasource_id is not None:
        rules = [
            rule
            for rule in rules
            if metrics.get(rule.metric_id)
            and metrics[rule.metric_id].datasource_id == datasource_id
        ]
    channel_ids = {
        channel_id
        for rule in rules
        for channel_id in json_loads(rule.channels_json, [])
    }
    channels = {
        channel.id: channel.name
        for channel in db.execute(
            select(NotificationChannel).where(NotificationChannel.id.in_(channel_ids))
        )
        .scalars()
        .all()
    }
    if not rules:
        return _table_reply("alert_rule_list", "当前还没有告警规则。", ["规则"], [])
    rows = []
    for rule in rules:
        metric = metrics.get(rule.metric_id)
        unit = metric.unit if metric else ""
        channel_names = [
            channels.get(channel_id, f"渠道#{channel_id}")
            for channel_id in json_loads(rule.channels_json, [])
        ]
        rows.append(
            [
                rule.name,
                metric.name if metric else "—",
                threshold_desc(rule, unit),
                rule.level,
                "启用" if rule.enabled else "停用",
                "、".join(channel_names) or "未绑定",
            ]
        )
    return _table_reply(
        "alert_rule_list",
        f"当前共 {len(rules)} 条告警规则。",
        ["规则", "指标", "条件", "级别", "状态", "通知渠道"],
        rows,
        [{"type": "alert_rules", "count": len(rules)}],
    )


def _alert_rule_manage_answer(
    db, message: str, datasource_id: int | None
) -> dict | None:
    if "规则" not in message:
        return None
    action = ""
    if any(word in message for word in ("删除", "删掉")):
        action = "delete"
    elif any(word in message for word in ("停用", "暂停", "关闭")):
        action = "disable"
    elif any(word in message for word in ("启用", "恢复", "开启")):
        action = "enable"
    if not action:
        return None

    rules = db.execute(select(AlertRule).order_by(AlertRule.id)).scalars().all()
    if _looks_like_question(message):
        hint = _alert_rule_list_answer(db, "查看告警规则列表", datasource_id)
        if hint is not None:
            hint["intent"] = "alert_rule_manage"
            hint["answer"] = (
                "告警规则支持停用、启用、删除，请用陈述句并指明规则名，"
                "例如：停用不良率超阈值规则。\n" + hint["answer"]
            )
        return hint
    matched = [rule for rule in rules if rule.name in message]
    if not matched:
        metric = find_metric(db, message, datasource_id)
        if metric is not None:
            matched = [rule for rule in rules if rule.metric_id == metric.id]
    if len(matched) != 1:
        hint = _alert_rule_list_answer(db, "查看告警规则列表", datasource_id)
        if hint is not None:
            hint["intent"] = "alert_rule_manage"
            hint["answer"] = (
                "请指明要操作的规则名称，例如：停用不良率超阈值规则。\n"
                + hint["answer"]
            )
        return hint

    rule = matched[0]
    rule_name = rule.name
    if action == "delete":
        db.execute(AlertEvent.__table__.delete().where(AlertEvent.rule_id == rule.id))
        db.delete(rule)
        db.commit()
        text = f"已删除告警规则「{rule_name}」，关联事件一并清理。"
    else:
        rule.enabled = action == "enable"
        db.commit()
        text = f"已{'启用' if rule.enabled else '停用'}告警规则「{rule_name}」。"
    result = _alert_rule_list_answer(db, "查看告警规则列表", datasource_id)
    if result is None:
        return _table_reply("alert_rule_manage", text, ["规则"], [[rule_name]])
    result["intent"] = "alert_rule_manage"
    result["answer"] = text + "\n" + result["answer"]
    return result


def _alert_stats_answer(
    db, message: str, datasource_id: int | None
) -> dict | None:
    if not any(
        word in message
        for word in (
            "告警统计",
            "未处置",
            "告警数量",
            "几条告警",
            "触发了几条",
            "告警情况",
            "告警汇总",
        )
    ):
        return None
    query = select(AlertEvent)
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
    period_text = ""
    if "今天" in message or "今日" in message:
        events = [
            event for event in events if event.created_at.date() == date.today()
        ]
        period_text = "今日"
    elif "本周" in message:
        start = date.today() - timedelta(days=6)
        events = [event for event in events if event.created_at.date() >= start]
        period_text = "近 7 天"
    elif "本月" in message:
        start = date.today().replace(day=1)
        events = [event for event in events if event.created_at.date() >= start]
        period_text = "本月"

    counts = {"firing": 0, "acknowledged": 0, "closed": 0}
    levels: dict[str, int] = {}
    for event in events:
        counts[event.status] = counts.get(event.status, 0) + 1
        if event.status in ("firing", "acknowledged"):
            levels[event.level] = levels.get(event.level, 0) + 1
    open_total = counts["firing"] + counts["acknowledged"]
    level_text = "、".join(
        f"{level} {count} 条" for level, count in sorted(levels.items())
    )
    scope = f"{period_text}共 {len(events)} 条告警，" if period_text else ""
    answer = (
        f"{scope}触发中 {counts['firing']} 条，已确认 {counts['acknowledged']} 条，"
        f"已关闭 {counts['closed']} 条；未处置（触发中+已确认）{open_total} 条"
        + (f"（{level_text}）" if level_text else "")
        + "。"
    )
    rows = [
        ["触发中", counts["firing"]],
        ["已确认", counts["acknowledged"]],
        ["已关闭", counts["closed"]],
        ["未处置合计", open_total],
    ]
    return _table_reply(
        "alert_stats",
        answer,
        ["状态", "数量"],
        rows,
        [{"type": "alert_events", "count": len(events)}],
    )


def _job_list_answer(db, message: str) -> dict | None:
    if not any(
        word in message
        for word in ("有哪些定时任务", "任务列表", "定时任务列表", "有哪些任务", "查看任务")
    ):
        return None
    jobs = db.execute(select(Job).order_by(Job.id)).scalars().all()
    if not jobs:
        return _table_reply("job_list", "当前还没有定时任务。", ["任务"], [])
    rows = [
        [
            job.name,
            _JOB_TYPE_TEXT.get(job.type, job.type),
            job.cron,
            "启用" if job.enabled else "停用",
            job.last_status or "—",
            job.last_run_at.strftime("%Y-%m-%d %H:%M") if job.last_run_at else "—",
        ]
        for job in jobs
    ]
    return _table_reply(
        "job_list",
        f"当前共 {len(jobs)} 个定时任务。",
        ["任务", "类型", "Cron", "状态", "上次结果", "上次执行"],
        rows,
        [{"type": "jobs", "count": len(jobs)}],
    )


def _job_runs_answer(db, message: str) -> dict | None:
    if not any(
        word in message
        for word in ("执行记录", "运行记录", "任务日志", "执行情况", "最近执行")
    ):
        return None
    runs = (
        db.execute(select(JobRun).order_by(JobRun.started_at.desc()).limit(10))
        .scalars()
        .all()
    )
    if not runs:
        return _table_reply("job_runs", "还没有任务执行记录。", ["任务"], [])
    job_ids = {run.job_id for run in runs}
    jobs = {
        job.id: job.name
        for job in db.execute(select(Job).where(Job.id.in_(job_ids)))
        .scalars()
        .all()
    }
    rows = [
        [
            run.started_at.strftime("%Y-%m-%d %H:%M"),
            jobs.get(run.job_id, f"任务#{run.job_id}"),
            run.status,
            run.message[:60],
        ]
        for run in runs
    ]
    return _table_reply(
        "job_runs",
        f"最近 {len(runs)} 条任务执行记录。",
        ["开始时间", "任务", "状态", "说明"],
        rows,
        [{"type": "job_runs", "count": len(runs)}],
    )


def _job_manage_answer(db, message: str) -> dict | None:
    action = ""
    if any(word in message for word in ("删除", "删掉")):
        action = "delete"
    elif any(word in message for word in ("停用", "暂停")):
        action = "disable"
    elif any(word in message for word in ("启用", "恢复")):
        action = "enable"
    if not action:
        return None
    jobs = db.execute(select(Job).order_by(Job.id)).scalars().all()
    matched = [job for job in jobs if job.name in message]
    if not matched and "任务" in message:
        if "巡检" in message or "告警" in message:
            matched = [job for job in jobs if job.type == "alert_check"]
        elif "报表" in message or "日报" in message:
            matched = [job for job in jobs if job.type == "report"]
        elif "同步" in message:
            matched = [job for job in jobs if job.type == "metadata_sync"]
        else:
            return _job_help_reply(jobs)
    if not matched:
        return None
    if len(matched) != 1 or _looks_like_question(message):
        return _job_help_reply(jobs)
    job = matched[0]
    job_name = job.name
    if action == "delete":
        db.delete(job)
        db.commit()
        text = f"已删除定时任务「{job_name}」。"
    else:
        job.enabled = action == "enable"
        db.commit()
        text = f"已{'启用' if job.enabled else '停用'}定时任务「{job_name}」。"
    try:
        reload_jobs(db)
    except Exception:  # noqa: BLE001
        pass
    return _table_reply(
        "job_manage",
        text,
        ["任务", "类型", "Cron", "状态"],
        [
            [
                job_name,
                _JOB_TYPE_TEXT.get(job.type, job.type),
                job.cron,
                "启用" if job.enabled else "停用",
            ]
        ],
        [{"type": "job", "job_name": job_name}],
    )


def _job_help_reply(jobs: list[Job]) -> dict:
    return _table_reply(
        "job_manage",
        "定时任务支持停用、启用、删除，请用陈述句并指明任务名，"
        "例如：停用测试日报任务。",
        ["任务", "类型", "状态"],
        [
            [job.name, _JOB_TYPE_TEXT.get(job.type, job.type), "启用" if job.enabled else "停用"]
            for job in jobs
        ],
    )


def _datasource_list_answer(db, message: str) -> dict | None:
    if not any(
        word in message
        for word in (
            "有哪些数据源",
            "数据源列表",
            "有哪些数据库",
            "数据库列表",
            "连接了哪些",
            "哪些库",
        )
    ):
        return None
    sources = db.execute(select(DataSource).order_by(DataSource.id)).scalars().all()
    if not sources:
        return _table_reply("datasource", "还没有配置数据源。", ["数据源"], [])
    counts = {
        row[0]: row[1]
        for row in db.execute(
            select(TableMeta.datasource_id, func.count())
            .group_by(TableMeta.datasource_id)
        ).all()
    }
    rows = []
    for source in sources:
        if source.type == "sqlite":
            location = source.database
        else:
            location = f"{source.host or '127.0.0.1'}:{source.port or ''}/{source.database}"
        rows.append(
            [
                source.name,
                source.type,
                location,
                "启用" if source.enabled else "停用",
                counts.get(source.id, 0),
            ]
        )
    return _table_reply(
        "datasource",
        f"当前共 {len(sources)} 个数据源。",
        ["数据源", "类型", "连接", "状态", "已同步表数"],
        rows,
        [{"type": "datasource", "count": len(sources)}],
    )


def _table_schema_answer(
    db, message: str, datasource: DataSource | None
) -> dict | None:
    if not any(
        word in message for word in ("字段", "表结构", "列定义", "有哪些列", "表定义")
    ):
        return None
    tables = _sync_tables(db, datasource.id if datasource is not None else None)
    lowered = message.lower()

    def _table_mentioned(table: TableMeta) -> bool:
        if table.table_name.lower() in lowered:
            return True
        comment = (table.table_comment or "").strip()
        if comment and (comment in message or comment.replace("表", "") in message):
            return True
        return False

    matched = [table for table in tables if _table_mentioned(table)]
    if not matched:
        matched = [
            table
            for table in tables
            if table.theme and table.theme != "其他" and table.theme in message
        ]
    if not matched:
        return None
    table = matched[0]
    columns = [
        column
        for column in json_loads(table.columns_json, [])
        if isinstance(column, dict)
    ]
    if not columns:
        return _table_reply(
            "table_schema",
            f"表「{table.table_name}」还没有字段信息，请先同步表结构。",
            ["表"],
            [[table.table_name]],
        )
    rows = [
        [
            column.get("name", ""),
            column.get("type", ""),
            "是" if column.get("nullable", True) else "否",
            "是" if column.get("primary_key") else "",
            column.get("comment") or "",
        ]
        for column in columns[:40]
    ]
    return _table_reply(
        "table_schema",
        f"表「{table.table_name}」共 {len(columns)} 个字段（主题：{table.theme}）。",
        ["字段", "类型", "可空", "主键", "注释"],
        rows,
        [{"type": "table", "table_id": table.id}],
        truncated=len(columns) > 40,
    )


def _channel_summary(channel: NotificationChannel) -> str:
    config = channel_out(channel)["config_masked"]
    if channel.type == "email":
        targets = config.get("to_addrs") or []
        return f"{config.get('smtp_host', '')} → {', '.join(targets)}"
    if channel.type == "wecom":
        return "webhook 已配置"
    return "模板消息已配置"


def _channel_list_answer(db, message: str) -> dict | None:
    if not any(
        word in message
        for word in ("通知渠道", "渠道列表", "有哪些渠道", "邮件渠道", "企微渠道")
    ):
        return None
    channels = (
        db.execute(select(NotificationChannel).order_by(NotificationChannel.id))
        .scalars()
        .all()
    )
    if not channels:
        return _table_reply("channel", "还没有配置通知渠道。", ["渠道"], [])
    rows = [
        [
            channel.name,
            _CHANNEL_TYPE_TEXT.get(channel.type, channel.type),
            "启用" if channel.enabled else "停用",
            _channel_summary(channel),
        ]
        for channel in channels
    ]
    return _table_reply(
        "channel",
        f"当前共 {len(channels)} 个通知渠道。",
        ["渠道", "类型", "状态", "配置摘要"],
        rows,
        [{"type": "channel", "count": len(channels)}],
    )


def _system_status_answer(db, message: str) -> dict | None:
    if not any(
        word in message
        for word in ("系统状态", "运行状态", "系统概况", "数据概况", "统计概览", "系统信息")
    ):
        return None
    firing = db.execute(
        select(AlertEvent).where(AlertEvent.status.in_(["firing", "acknowledged"]))
    ).scalars().all()
    counts = [
        ["数据源", len(db.execute(select(DataSource)).scalars().all())],
        ["已同步表", len(db.execute(select(TableMeta)).scalars().all())],
        ["指标", len(db.execute(select(Metric)).scalars().all())],
        ["报表", len(db.execute(select(Report)).scalars().all())],
        ["报表快照", len(db.execute(select(ReportSnapshot)).scalars().all())],
        ["定时任务", len(db.execute(select(Job)).scalars().all())],
        ["通知渠道", len(db.execute(select(NotificationChannel)).scalars().all())],
        ["未处置告警", len(firing)],
        [
            "大模型",
            f"已启用（{settings.llm_model}）" if settings.llm_base_url else "未配置",
        ],
    ]
    answer = "系统运行概况：" + "，".join(f"{name} {value}" for name, value in counts) + "。"
    return _table_reply(
        "system",
        answer,
        ["项目", "数值"],
        counts,
        [{"type": "system"}],
    )


def _audit_list_answer(db, message: str) -> dict | None:
    if not any(
        word in message for word in ("操作日志", "审计日志", "最近操作", "操作记录")
    ):
        return None
    logs = (
        db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(10))
        .scalars()
        .all()
    )
    if not logs:
        return _table_reply("audit", "还没有操作日志。", ["时间"], [])
    rows = [
        [
            log.created_at.strftime("%Y-%m-%d %H:%M"),
            log.actor,
            log.action,
            log.object_type,
            log.status_code,
        ]
        for log in logs
    ]
    return _table_reply(
        "audit",
        f"最近 {len(logs)} 条操作记录。",
        ["时间", "操作者", "操作", "对象", "状态码"],
        rows,
        [{"type": "audit", "count": len(logs)}],
    )


def _chitchat_answer(message: str) -> dict | None:
    text = message.strip().lower()
    greetings = (
        "你好",
        "您好",
        "在吗",
        "在不在",
        "谢谢",
        "感谢",
        "辛苦",
        "早上好",
        "下午好",
        "晚上好",
        "哈喽",
    )
    if len(text) <= 12 and (text in ("hi", "hello", "hey") or any(word in text for word in greetings)):
        return {
            "intent": "chitchat",
            "answer": (
                "你好，我是风控报表智能体。可以查指标、看趋势与环比、生成报表、"
                "巡检处置告警、配置定时任务，也可以直接提一个数据问题。"
            ),
            "data": None,
            "sources": [],
        }
    if len(text) <= 12 and any(word in text for word in ("你是谁", "你叫什么")):
        return {
            "intent": "chitchat",
            "answer": (
                "我是风控报表智能体，负责取数、报表、告警与定时任务；"
                "所有查询只读执行，结果附口径与来源。"
            ),
            "data": None,
            "sources": [],
        }
    return None


def chat(
    db,
    message: str,
    biz_date: str | None = None,
    datasource_id: int | None = None,
    history=None,
) -> dict:
    message = (message or "").strip()
    if not message:
        return {
            "intent": "help",
            "answer": "请输入问题，例如：昨天的不良贷款率是多少？",
            "data": None,
            "sources": [],
        }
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
    llm_date = _llm_biz_date(message) if _needs_llm_date(message, biz_date) else None
    if llm_date:
        resolve_date = llm_date

    rule_manage_result = _alert_rule_manage_answer(db, message, datasource_id)
    if rule_manage_result is not None:
        return rule_manage_result

    job_manage_result = _job_manage_answer(db, message)
    if job_manage_result is not None:
        return job_manage_result

    job_runs_result = _job_runs_answer(db, message)
    if job_runs_result is not None:
        return job_runs_result

    job_list_result = _job_list_answer(db, message)
    if job_list_result is not None:
        return job_list_result

    job_result = _create_job_answer(db, message, datasource_id)
    if job_result is not None:
        return job_result

    edit_result = _report_edit_answer(db, message, datasource_id)
    if edit_result is not None:
        return edit_result

    view_result = _report_view_answer(db, message)
    if view_result is not None:
        return view_result

    history_result = _report_history_answer(db, message)
    if history_result is not None:
        return history_result

    report_list_result = _report_list_answer(db, message)
    if report_list_result is not None:
        return report_list_result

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
        rule_list_result = _alert_rule_list_answer(db, message, datasource_id)
        if rule_list_result is not None:
            return rule_list_result
        rule_result = _create_rule_answer(db, message, datasource_id)
        if rule_result is not None:
            return rule_result
        action_result = _alert_action_answer(db, message, datasource_id)
        if action_result is not None:
            return action_result
        stats_result = _alert_stats_answer(db, message, datasource_id)
        if stats_result is not None:
            return stats_result
        return _alert_answer(db, datasource_id)

    if any(word in message for word in ("有哪些指标", "指标列表", "指标清单")):
        return _metric_list_answer(db, datasource_id)

    schema_result = _table_schema_answer(db, message, datasource)
    if schema_result is not None:
        return schema_result

    if any(word in message for word in ("有哪些表", "表列表", "哪些数据表", "表结构")):
        return _table_list_answer(db, datasource)

    datasource_result = _datasource_list_answer(db, message)
    if datasource_result is not None:
        return datasource_result

    channel_result = _channel_list_answer(db, message)
    if channel_result is not None:
        return channel_result

    system_result = _system_status_answer(db, message)
    if system_result is not None:
        return system_result

    audit_result = _audit_list_answer(db, message)
    if audit_result is not None:
        return audit_result

    chitchat_result = _chitchat_answer(message)
    if chitchat_result is not None:
        return chitchat_result

    if _wants_period_curve(message):
        curve_metric = find_metric(db, message, datasource_id)
        if curve_metric is None and _is_followup(message):
            curve_metric = _followup_metric(db, history, datasource_id)
        if curve_metric is not None:
            return _period_curve_answer(
                db,
                curve_metric,
                _period_compare_anchor(message, biz_date or llm_date),
                _curve_months(message),
            )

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
                _period_compare_anchor(message, biz_date or llm_date),
                message,
            )

    if _wants_trend(message):
        trend_metric = find_metric(db, message, datasource_id)
        if trend_metric is None and _is_followup(message):
            trend_metric = _followup_metric(db, history, datasource_id)
        if trend_metric is not None:
            trend_months = _trend_months(message)
            if trend_months:
                return _monthly_trend_answer(
                    db,
                    trend_metric,
                    _period_compare_anchor(message, biz_date or llm_date),
                    trend_months,
                )
            return _trend_answer(
                db, trend_metric, resolve_date, _trend_days(message)
            )

    understands_metric = find_metric(db, message, datasource_id)
    if understands_metric is not None and any(
        word in message
        for word in ("定义", "口径", "含义", "什么意思", "怎么算", "如何计算", "公式", "计算逻辑")
    ):
        return _metric_explain_answer(understands_metric)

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

    route_result = _llm_route_answer(
        db, message, resolve_date, biz_date, datasource_id, datasource, history
    )
    if route_result is not None:
        return route_result

    chitchat_fallback = _chitchat_answer(message)
    if chitchat_fallback is not None:
        return chitchat_fallback

    return {
        "intent": "help",
        "answer": _help_text(db, datasource),
        "data": None,
        "sources": [],
    }
