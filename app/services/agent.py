"""智能问答：规则路由优先，可选大模型 NL2SQL 兜底。"""
import json
import re
from datetime import date, timedelta

import httpx
from sqlalchemy import select

from app.config import settings
from app.models import AlertEvent, AlertRule, DataSource, Metric, Report, TableMeta
from app.services.connectors import execute_readonly
from app.services.metrics import compute_metric
from app.services.reports import generate_snapshot
from app.utils import default_biz_date, json_loads, valid_date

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


def find_metric(db, text: str, datasource_id: int | None = None) -> Metric | None:
    for alias, full_name in _METRIC_ALIASES.items():
        if alias in text:
            text = text + full_name
    lowered = (text or "").lower()
    query = select(Metric)
    if datasource_id is not None:
        query = query.where(Metric.datasource_id == datasource_id)
    metrics = db.execute(query).scalars().all()
    matched = [
        metric
        for metric in metrics
        if metric.name in text or metric.code.lower() in lowered
    ]
    matched.sort(key=lambda metric: len(metric.name), reverse=True)
    return matched[0] if matched else None


def find_report(db, text: str) -> Report | None:
    reports = db.execute(select(Report)).scalars().all()
    for report in reports:
        if report.name in text:
            return report
    return reports[0] if len(reports) == 1 else None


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
        "2. 生成报表，例如：生成风控日报\n"
        "3. 查看告警，例如：最近有哪些告警？\n"
        "4. 配置大模型后，可用自然语言查询当前数据库中的已同步表（只读 SQL）。\n\n"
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
    db, message: str, biz_date: str | None = None, datasource_id: int | None = None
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

    reports = db.execute(select(Report)).scalars().all()
    named_report = next((item for item in reports if item.name in message), None)
    wants_report = any(word in message for word in ("生成", "出", "跑"))
    if named_report is not None and wants_report:
        return _report_answer(db, named_report, resolve_date)
    if "报表" in message and wants_report:
        report = reports[0] if len(reports) == 1 else find_report(db, message)
        if report is not None:
            return _report_answer(db, report, resolve_date)

    if "告警" in message or "预警" in message:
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

    metric = find_metric(db, message, datasource_id)
    if metric is not None:
        return _metric_answer(db, metric, resolve_date)

    nl2sql_result = _nl2sql_answer(db, message, resolve_date, datasource_id)
    if nl2sql_result is not None:
        return nl2sql_result

    return {
        "intent": "help",
        "answer": _help_text(db, datasource),
        "data": None,
        "sources": [],
    }
