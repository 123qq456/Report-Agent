import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import Base, engine
from app.main import app

client = TestClient(app)


def setup_module(_module):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_end_to_end(tmp_path):
    source = tmp_path / "risk_source.db"
    connection = sqlite3.connect(source)
    connection.executescript(
        """
        CREATE TABLE loans (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER,
            balance REAL,
            status TEXT,
            overdue_days INTEGER,
            disb_date TEXT
        );
        """
    )
    connection.executemany(
        "INSERT INTO loans VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1, 1, 100000, "NORMAL", 0, "2025-01-01"),
            (2, 2, 50000, "BAD", 120, "2025-02-01"),
            (3, 3, 30000, "OVERDUE", 20, "2025-03-01"),
        ],
    )
    connection.commit()
    connection.close()

    response = client.post(
        "/api/datasources",
        json={
            "name": "测试风控库",
            "type": "sqlite",
            "database": str(source),
        },
    )
    assert response.status_code == 200, response.text
    datasource_id = response.json()["id"]

    response = client.post(f"/api/datasources/{datasource_id}/test")
    assert response.status_code == 200
    assert response.json()["ok"] is True

    response = client.post(f"/api/datasources/{datasource_id}/sync")
    assert response.status_code == 200, response.text
    assert response.json()["sync"]["synced"] == 1

    response = client.get(f"/api/datasources/{datasource_id}/tables")
    assert response.status_code == 200
    tables = response.json()
    assert len(tables) == 1
    assert tables[0]["theme"] == "借据"
    table_id = tables[0]["id"]

    response = client.post(
        f"/api/metadata/tables/{table_id}/confirm",
        json={"theme": "借据", "confirmed": True},
    )
    assert response.status_code == 200
    assert response.json()["confirmed"] is True

    response = client.post(
        "/api/agent/chat",
        json={"message": "有哪些表？", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "meta"
    assert "loans" in response.json()["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "查看 loans 表前 2 行", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["intent"] == "table"
    assert len(preview["data"]["rows"]) == 2

    metric_sql = (
        "SELECT ROUND(100.0 * SUM(CASE WHEN status = 'BAD' OR overdue_days >= 90 "
        "THEN balance ELSE 0 END) / NULLIF(SUM(balance), 0), 4) AS npl_rate\n"
        "FROM loans\n"
        "WHERE disb_date <= '${biz_date}'"
    )
    response = client.post(
        "/api/metrics",
        json={
            "datasource_id": datasource_id,
            "name": "不良贷款率",
            "code": "NPL_RATE",
            "category": "资产质量",
            "unit": "%",
            "decimals": 2,
            "sql_template": metric_sql,
        },
    )
    assert response.status_code == 200, response.text
    metric_id = response.json()["id"]

    response = client.post(
        f"/api/metrics/{metric_id}/trial",
        json={"biz_date": "2030-01-01"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["value"] == pytest.approx(27.7778, abs=1e-4)

    response = client.post(f"/api/metrics/{metric_id}/status", json={"status": "published"})
    assert response.status_code == 200

    response = client.post(
        "/api/metrics",
        json={
            "datasource_id": datasource_id,
            "name": "M1逾期率",
            "code": "M1_OD_RATE",
            "category": "资产质量",
            "unit": "%",
            "decimals": 2,
            "sql_template": metric_sql,
        },
    )
    assert response.status_code == 200, response.text

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款率最近 7 天趋势", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    trend = response.json()
    assert trend["intent"] == "trend"
    assert len(trend["data"]["rows"]) == 7
    assert len(trend["data"]["chart"]["points"]) == 7

    from datetime import date, timedelta

    from app.database import SessionLocal
    from app.models import MetricValue

    today = date.today()
    last_month_end = today.replace(day=1) - timedelta(days=1)
    prev_month_end = last_month_end.replace(day=1) - timedelta(days=1)
    with SessionLocal() as db:
        db.add(
            MetricValue(
                metric_id=metric_id,
                biz_date=prev_month_end.isoformat(),
                value=2.5,
                raw_json="{}",
            )
        )
        db.add(
            MetricValue(
                metric_id=metric_id,
                biz_date=last_month_end.isoformat(),
                value=2.6,
                raw_json="{}",
            )
        )
        db.commit()

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款率环比曲线", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    curve = response.json()
    assert curve["intent"] == "period_curve"
    assert "环比" in curve["answer"]
    assert len(curve["data"]["chart"]["points"]) >= 2
    assert len(curve["data"]["rows"]) >= 3

    response = client.post(
        "/api/agent/chat",
        json={"message": "M1逾期率环比曲线", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    shortage = response.json()
    assert shortage["intent"] == "period_curve"
    assert "历史快照不足" in shortage["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "近3个月不良贷款率走势", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    monthly = response.json()
    assert monthly["intent"] == "trend"
    assert "近 3 个月" in monthly["answer"]
    assert len(monthly["data"]["chart"]["points"]) >= 2
    assert monthly["sources"][-1]["type"] == "metric_month_trend"

    response = client.post(
        "/api/agent/chat",
        json={
            "message": "对比不良贷款率和逾期率",
            "datasource_id": datasource_id,
        },
    )
    assert response.status_code == 200, response.text
    compare = response.json()
    assert compare["intent"] == "compare"
    assert len(compare["data"]["rows"]) == 2

    response = client.post(
        "/api/agent/chat",
        json={
            "message": "那最近 3 天呢？",
            "datasource_id": datasource_id,
            "history": [{"role": "user", "content": "对比不良贷款率和逾期率"}],
        },
    )
    assert response.status_code == 200, response.text
    followup_trend = response.json()
    assert followup_trend["intent"] == "trend"
    assert len(followup_trend["data"]["rows"]) == 3

    response = client.post(
        "/api/agent/sessions", json={"datasource_id": datasource_id}
    )
    assert response.status_code == 200, response.text
    session_id = response.json()["id"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款率是多少？", "session_id": session_id},
    )
    assert response.status_code == 200, response.text
    first_turn = response.json()
    assert first_turn["session"]["id"] == session_id
    assert first_turn["session"]["title"] == "不良贷款率是多少？"

    response = client.post(
        "/api/agent/chat",
        json={"message": "那昨天呢？", "session_id": session_id},
    )
    assert response.status_code == 200, response.text
    followup_turn = response.json()
    assert followup_turn["intent"] == "metric"
    assert "不良贷款率" in followup_turn["answer"]

    sessions = client.get("/api/agent/sessions").json()
    listed = next(item for item in sessions if item["id"] == session_id)
    assert listed["message_count"] == 4
    assert listed["datasource_id"] == datasource_id

    messages = client.get(f"/api/agent/sessions/{session_id}/messages").json()
    assert [item["role"] for item in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert messages[-1]["response"]["intent"] == "metric"

    response = client.patch(
        f"/api/agent/sessions/{session_id}", json={"title": "不良率排查"}
    )
    assert response.status_code == 200
    assert response.json()["title"] == "不良率排查"

    other = client.post(
        "/api/agent/sessions", json={"datasource_id": datasource_id}
    ).json()
    assert client.get(f"/api/agent/sessions/{other['id']}/messages").json() == []
    response = client.post(
        "/api/agent/chat",
        json={"message": "那昨天呢？", "session_id": other["id"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "help"

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款率是多少？", "session_id": 999999},
    )
    assert response.status_code == 404

    response = client.delete(f"/api/agent/sessions/{session_id}")
    assert response.status_code == 200
    assert client.get(f"/api/agent/sessions/{session_id}/messages").status_code == 404
    assert all(
        item["id"] != session_id for item in client.get("/api/agent/sessions").json()
    )

    response = client.post(
        "/api/agent/chat",
        json={"message": "当不良贷款率超过 50% 时告警", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    rule_answer = response.json()
    assert rule_answer["intent"] == "alert_rule"
    assert "不良贷款率" in rule_answer["answer"]

    rules = client.get("/api/alerts/rules").json()
    chat_rule = next(
        rule
        for rule in rules
        if rule["operator"] == "gt" and rule["threshold1"] == 50
    )
    assert chat_rule["level"] == "P2"
    assert chat_rule["enabled"] is True

    response = client.post(
        "/api/agent/chat",
        json={"message": "当不良贷款率超过 50% 时告警", "datasource_id": datasource_id},
    )
    assert response.status_code == 200
    assert "已存在" in response.json()["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良率超过 10% 会告警吗？", "datasource_id": datasource_id},
    )
    assert response.status_code == 200
    assert response.json()["intent"] == "alert"

    response = client.post(
        "/api/reports",
        json={"name": "测试风控日报", "metric_ids": [metric_id]},
    )
    assert response.status_code == 200, response.text
    report_id = response.json()["id"]

    response = client.post(
        f"/api/reports/{report_id}/generate", json={"biz_date": "2030-01-01"}
    )
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["payload"]["items"][0]["value"] == pytest.approx(27.7778, abs=1e-4)

    response = client.get(f"/api/reports/snapshots/{snapshot['id']}/excel")
    assert response.status_code == 200
    assert response.content[:2] == b"PK"

    response = client.post(
        "/api/agent/chat",
        json={"message": "把M1逾期率加到测试风控日报", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "report_edit"
    assert len(client.get(f"/api/reports/{report_id}").json()["metric_ids"]) == 2

    response = client.post(
        "/api/agent/chat",
        json={"message": "测试风控日报包含哪些指标？", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    view_answer = response.json()
    assert view_answer["intent"] == "report_view"
    assert "M1逾期率" in view_answer["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "把M1逾期率从测试风控日报移除", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "report_edit"
    assert len(client.get(f"/api/reports/{report_id}").json()["metric_ids"]) == 1

    response = client.post(
        "/api/alerts/rules",
        json={
            "name": "不良率超阈值",
            "metric_id": metric_id,
            "operator": "gt",
            "threshold1": 10,
            "level": "P1",
            "channels": [],
            "silence_minutes": 60,
        },
    )
    assert response.status_code == 200, response.text
    rule_id = response.json()["id"]

    response = client.post(
        "/api/alerts/check", json={"biz_date": "2030-01-01"}
    )
    assert response.status_code == 200, response.text
    firing = [item for item in response.json() if item["status"] == "firing"]
    assert firing and firing[0]["rule_id"] == rule_id

    response = client.get("/api/alerts/events")
    assert response.status_code == 200
    events = response.json()
    assert events and events[0]["rule_name"] == "不良率超阈值"
    event_id = events[0]["id"]

    response = client.post(
        f"/api/alerts/events/{event_id}/ack", json={"actor": "pytest"}
    )
    assert response.status_code == 200
    assert response.json()["status"] == "acknowledged"

    response = client.post(
        "/api/jobs",
        json={
            "name": "测试日报任务",
            "type": "report",
            "cron": "0 8 * * *",
            "target_id": report_id,
        },
    )
    assert response.status_code == 200, response.text
    job_id = response.json()["id"]

    response = client.post(f"/api/jobs/{job_id}/run")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "success"

    response = client.post(
        "/api/agent/chat",
        json={"message": "每天早上 7 点生成测试风控日报", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    job_answer = response.json()
    assert job_answer["intent"] == "job"
    assert "0 7 * * *" in job_answer["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "每小时执行一次告警巡检", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "job"
    assert "0 * * * *" in response.json()["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "每天早上 7 点生成测试风控日报", "datasource_id": datasource_id},
    )
    assert response.status_code == 200
    assert "已存在" in response.json()["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "每天几点生成报表？", "datasource_id": datasource_id},
    )
    assert response.status_code == 200
    assert "陈述式指令" in response.json()["answer"]

    jobs = client.get("/api/jobs").json()
    assert any(job["cron"] == "0 7 * * *" for job in jobs)
    assert any(job["type"] == "alert_check" and job["cron"] == "0 * * * *" for job in jobs)

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款率是多少？", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["intent"] == "metric"
    assert "不良贷款率" in answer["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款比例是多少？", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    fuzzy_answer = response.json()
    assert fuzzy_answer["intent"] == "metric"
    assert "不良贷款率" in fuzzy_answer["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "逾期比例是多少？", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    fuzzy_answer = response.json()
    assert fuzzy_answer["intent"] == "metric"
    assert "M1逾期率" in fuzzy_answer["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款率环比", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["intent"] == "period_compare"
    assert "环比" in answer["answer"]
    source = answer["sources"][0]
    assert source["previous_date"] < source["current_date"]

    response = client.post(
        "/api/agent/chat",
        json={
            "message": "那昨天呢？",
            "datasource_id": datasource_id,
            "history": [
                {"role": "user", "content": "不良贷款率是多少？"},
                {"role": "assistant", "content": "不良贷款率（数据日期 ...）"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    followup = response.json()
    assert followup["intent"] == "metric"
    assert "不良贷款率" in followup["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "执行告警巡检", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    check = response.json()
    assert check["intent"] == "alert_check"
    assert any("不良率超阈值" in row[0] for row in check["data"]["rows"])

    extra_intents = [
        ("有哪些指标？", "metric_list", "不良贷款率"),
        ("不良贷款率的定义是什么？", "metric_explain", "口径"),
        ("有哪些报表？", "report_list", "报表"),
        ("测试风控日报最近生成记录", "report_history", "快照"),
        ("有哪些告警规则？", "alert_rule_list", "告警规则"),
        ("还有几条未处置告警？", "alert_stats", "未处置"),
        ("有哪些定时任务？", "job_list", "定时任务"),
        ("最近任务执行记录", "job_runs", "执行记录"),
        ("loans 表结构", "table_schema", "字段"),
        ("有哪些数据源？", "datasource", "数据源"),
        ("有哪些通知渠道？", "channel", "通知渠道"),
        ("系统运行状态", "system", "指标"),
        ("最近操作记录", "audit", "操作记录"),
        ("你好", "chitchat", "风控报表智能体"),
    ]
    for message, intent, keyword in extra_intents:
        response = client.post(
            "/api/agent/chat", json={"message": message, "datasource_id": datasource_id}
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["intent"] == intent, (message, payload)
        assert keyword in payload["answer"], (message, payload)

    response = client.post(
        "/api/agent/chat",
        json={"message": "停用不良率超阈值规则", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "alert_rule_manage"
    assert "已停用" in response.json()["answer"]
    rules = {
        item["name"]: item for item in client.get("/api/alerts/rules").json()
    }
    assert rules["不良率超阈值"]["enabled"] is False

    response = client.post(
        "/api/agent/chat",
        json={"message": "启用不良率超阈值规则", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert "已启用" in response.json()["answer"]
    rules = {
        item["name"]: item for item in client.get("/api/alerts/rules").json()
    }
    assert rules["不良率超阈值"]["enabled"] is True

    response = client.post(
        "/api/agent/chat",
        json={"message": "停用测试日报任务", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "job_manage"
    assert "已停用" in response.json()["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "启用测试日报任务", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "job_manage"
    assert "已启用" in response.json()["answer"]

    response = client.get("/api/agent/intents")
    assert response.status_code == 200
    intents = response.json()
    assert len(intents) >= 30
    names = {item["name"] for item in intents}
    assert {"metric", "period_compare", "alert_rule_manage", "system", "chitchat", "clarify"} <= names

    response = client.post(
        "/api/agent/chat",
        json={"message": "确认最新告警", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    ack_answer = response.json()
    assert ack_answer["intent"] == "alert_action"
    assert "确认" in ack_answer["answer"]

    response = client.post(
        "/api/agent/chat",
        json={"message": "关闭最新告警", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    close_answer = response.json()
    assert close_answer["intent"] == "alert_action"
    assert "已关闭" in close_answer["answer"]
    assert client.get("/api/alerts/events").json()[0]["status"] == "closed"

    response = client.post(
        "/api/agent/chat",
        json={"message": "不良贷款率是多少？", "datasource_id": 999999},
    )
    assert response.status_code == 200
    assert response.json()["intent"] == "error"

    response = client.post("/api/agent/chat", json={"message": "最近有哪些告警？"})
    assert response.status_code == 200
    assert response.json()["intent"] == "alert"

    response = client.get("/api/system/stats")
    assert response.status_code == 200
    stats = response.json()
    assert stats["datasources"] == 1
    assert stats["metrics"] == 2
    assert stats["tables"] == 1

    response = client.get("/api/system/audit")
    assert response.status_code == 200
    assert len(response.json()) > 0

    response = client.post(
        "/api/metrics",
        json={
            "datasource_id": datasource_id,
            "name": "危险指标",
            "code": "DANGEROUS",
            "sql_template": "DELETE FROM loans",
        },
    )
    assert response.status_code == 400

    settings.api_key = "smoke-test-key"
    try:
        assert client.get("/api/metrics").status_code == 401
        assert (
            client.get(
                "/api/metrics", headers={"X-API-Key": "smoke-test-key"}
            ).status_code
            == 200
        )
    finally:
        settings.api_key = ""


def test_hybrid_llm_route(monkeypatch):
    from app.config import settings as app_settings
    from app.services import agent

    sources = client.get("/api/datasources").json()
    datasource_id = next(
        source["id"] for source in sources if source["name"] == "测试风控库"
    )
    monkeypatch.setattr(app_settings, "llm_base_url", "http://mock.local")

    monkeypatch.setattr(
        agent,
        "_llm_route_spec",
        lambda *args, **kwargs: {
            "intent": "metric",
            "confidence": 0.93,
            "metric": "不良贷款率",
        },
    )
    response = client.post(
        "/api/agent/chat",
        json={"message": "帮我分析下风险状况", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    routed = response.json()
    assert routed["intent"] == "metric"
    assert "不良贷款率" in routed["answer"]
    assert routed["sources"][-1]["type"] == "intent_route"
    assert routed["sources"][-1]["by"] == "llm"

    monkeypatch.setattr(
        agent,
        "_llm_route_spec",
        lambda *args, **kwargs: {
            "intent": "metric",
            "confidence": 0.35,
            "metric": "不良贷款率",
        },
    )
    response = client.post(
        "/api/agent/chat",
        json={"message": "帮我分析下风险状况", "datasource_id": datasource_id},
    )
    clarify = response.json()
    assert clarify["intent"] == "clarify"
    assert "可以试试" in clarify["answer"]

    monkeypatch.setattr(
        agent,
        "_llm_route_spec",
        lambda *args, **kwargs: {"intent": "action", "confidence": 0.98},
    )
    response = client.post(
        "/api/agent/chat",
        json={"message": "删除那个东西", "datasource_id": datasource_id},
    )
    action_clarify = response.json()
    assert action_clarify["intent"] == "clarify"
    assert "操作类" in action_clarify["answer"]

    def _boom(*args, **kwargs):
        raise RuntimeError("mock timeout")

    monkeypatch.setattr(agent, "_llm_route_spec", _boom)
    response = client.post(
        "/api/agent/chat",
        json={"message": "帮我分析下风险状况", "datasource_id": datasource_id},
    )
    unavailable = response.json()
    assert unavailable["intent"] == "clarify"
    assert "智能路由暂不可用" in unavailable["answer"]


def test_unmatched_without_llm_returns_help():
    sources = client.get("/api/datasources").json()
    datasource_id = next(
        source["id"] for source in sources if source["name"] == "测试风控库"
    )
    response = client.post(
        "/api/agent/chat",
        json={"message": "帮我分析下风险状况", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["intent"] == "help"


def test_llm_fuzzy_date(monkeypatch):
    from app.config import settings as app_settings
    from app.services import agent
    from app.utils import default_biz_date

    sources = client.get("/api/datasources").json()
    datasource_id = next(
        source["id"] for source in sources if source["name"] == "测试风控库"
    )
    monkeypatch.setattr(app_settings, "llm_base_url", "http://mock.local")

    monkeypatch.setattr(agent, "_llm_biz_date", lambda message: "2026-09-30")
    response = client.post(
        "/api/agent/chat",
        json={"message": "截止到上季度末的不良率是多少", "datasource_id": datasource_id},
    )
    assert response.status_code == 200, response.text
    fuzzy = response.json()
    assert fuzzy["intent"] == "metric"
    assert "2026-09-30" in fuzzy["answer"]

    monkeypatch.setattr(agent, "_llm_biz_date", lambda message: None)
    response = client.post(
        "/api/agent/chat",
        json={"message": "截止到上季度末的不良率是多少", "datasource_id": datasource_id},
    )
    assert f"数据日期 {default_biz_date()}" in response.json()["answer"]
