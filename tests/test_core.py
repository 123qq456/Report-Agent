import pytest

from app.services.alerts import compare
from app.services.connectors import render_sql, validate_readonly_sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "WITH t AS (SELECT 1 AS x) SELECT * FROM t",
        "SELECT * FROM loans WHERE disb_date <= '${biz_date}'",
    ],
)
def test_sql_guard_allows_select(sql):
    assert validate_readonly_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM loans",
        "UPDATE loans SET balance = 0",
        "SELECT 1; DROP TABLE loans",
        "-- comment\nSELECT 1",
        "SELECT * INTO backup FROM loans",
        "DROP TABLE loans",
    ],
)
def test_sql_guard_blocks_writes(sql):
    with pytest.raises(ValueError):
        validate_readonly_sql(sql)


def test_render_sql_date_and_params():
    sql = render_sql(
        "SELECT * FROM t WHERE d = '${biz_date}' AND name = '${name}' AND n = ${n}",
        "2026-12-03",
        {"name": "O'Reilly", "n": 3},
    )
    assert "2026-12-03" in sql
    assert "O''Reilly" in sql
    assert "n = 3" in sql


def test_render_sql_rejects_bad_date():
    with pytest.raises(ValueError):
        render_sql("SELECT '${biz_date}'", "2026/12/03")


@pytest.mark.parametrize(
    ("operator", "value", "threshold1", "threshold2", "expected"),
    [
        ("gt", 4.1, 4.0, None, True),
        ("ge", 4.0, 4.0, None, True),
        ("lt", 3.9, 4.0, None, True),
        ("le", 4.0, 4.0, None, True),
        ("eq", 4.0, 4.0, None, True),
        ("between", 3.5, 3.0, 4.0, True),
        ("between", 2.5, 3.0, 4.0, False),
    ],
)
def test_alert_compare(operator, value, threshold1, threshold2, expected):
    assert compare(operator, value, threshold1, threshold2) is expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("统计每个城市有多少客户，按人数降序", True),
        ("各产品还款金额排名", True),
        ("按产品统计逾期金额", True),
        ("不良贷款率是多少？", False),
        ("每天早上 7 点生成测试风控日报", False),
        ("看借据表前 5 行", False),
    ],
)
def test_breakdown_routing_predicate(message, expected):
    from app.services.agent import _wants_breakdown

    assert _wants_breakdown(message) is expected


@pytest.mark.parametrize(
    ("biz_date", "months", "days", "expected"),
    [
        ("2026-12-04", 0, -1, "2026-12-03"),
        ("2026-01-01", 0, -1, "2025-12-31"),
        ("2026-03-31", -1, 0, "2026-02-28"),
        ("2026-12-04", -12, 0, "2025-12-04"),
        ("2026-12-04", 0, -7, "2026-11-27"),
    ],
)
def test_shift_date(biz_date, months, days, expected):
    from app.services.agent import _shift_date

    assert _shift_date(biz_date, months=months, days=days) == expected


@pytest.mark.parametrize(
    ("message", "mode", "label"),
    [
        ("不良贷款率环比", "环比", "上一日"),
        ("不良贷款率环比上月", "环比", "上月同期"),
        ("不良贷款率较上周", "环比", "上周同期"),
        ("不良贷款率同比", "同比", "去年同期"),
    ],
)
def test_period_compare_spec(message, mode, label):
    from app.services.agent import _period_compare_spec

    spec = _period_compare_spec(message)
    assert spec["mode"] == mode
    assert spec["label"] == label


def test_period_compare_anchor():
    from datetime import date, timedelta

    from app.services.agent import _period_compare_anchor
    from app.utils import default_biz_date

    assert _period_compare_anchor("M1逾期率环比上月") == default_biz_date()
    assert _period_compare_anchor("2026-12-03 的不良率环比") == "2026-12-03"
    assert _period_compare_anchor("昨天的不良率环比") == (
        date.today() - timedelta(days=1)
    ).isoformat()


def test_intent_catalog():
    from app.services.agent import INTENT_CATALOG

    names = [item["name"] for item in INTENT_CATALOG]
    assert len(names) == len(set(names))
    assert {"metric", "metric_list", "metric_explain", "period_compare",
            "report_list", "report_history", "alert_stats", "alert_rule_list",
            "alert_rule_manage", "job_list", "job_runs", "job_manage",
            "table_schema", "datasource", "channel", "system", "audit",
            "chitchat", "help"} <= set(names)
    for item in INTENT_CATALOG:
        assert item["label"] and item["kind"] in ("查询", "操作", "系统", "其他")
        assert item["examples"]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("不良贷款率环比曲线", True),
        ("M1逾期率环比走势", True),
        ("不良率环比趋势", True),
        ("不良贷款率环比", False),
        ("不良贷款率最近 7 天趋势", False),
    ],
)
def test_wants_period_curve(message, expected):
    from app.services.agent import _wants_period_curve

    assert _wants_period_curve(message) is expected


@pytest.mark.parametrize(
    ("message", "months"),
    [
        ("不良贷款率环比曲线", 7),
        ("最近 12 个月不良率环比曲线", 12),
        ("不良率环比曲线 半年", 7),
        ("不良率环比曲线 一年", 13),
    ],
)
def test_curve_months(message, months):
    from app.services.agent import _curve_months

    assert _curve_months(message) == months


def test_first_of_month():
    from datetime import date

    from app.services.agent import _first_of_month

    assert _first_of_month(date(2026, 12, 4), 6) == date(2026, 6, 1)
    assert _first_of_month(date(2026, 1, 15), 6) == date(2025, 7, 1)


def test_backfill_months_before():
    from datetime import date

    from app.services.history import _months_before

    endpoints = _months_before(date(2026, 12, 4), 6)
    assert endpoints[0].isoformat() == "2026-06-30"
    assert endpoints[-1].isoformat() == "2026-11-30"
    spring = _months_before(date(2026, 1, 15), 6)
    assert spring[0].isoformat() == "2025-07-31"
    assert spring[-1].isoformat() == "2025-12-31"


def test_parse_llm_json_variants():
    from app.services.agent import _parse_llm_json

    fenced = _parse_llm_json('```json\n{"intent": "metric", "confidence": 0.9}\n```')
    assert fenced["intent"] == "metric"
    noisy = _parse_llm_json('前缀 {"intent": "help", "confidence": 0.4} 后缀')
    assert noisy["confidence"] == 0.4
    with pytest.raises(ValueError):
        _parse_llm_json("没有 JSON 的回答")


def test_clarify_reply_shape():
    from app.services.agent import _clarify_reply

    reply = _clarify_reply(
        {"intent": "action", "confidence": 0.9, "clarification": "要生成哪份报表？"}
    )
    assert reply["intent"] == "clarify"
    assert "要生成哪份报表？" in reply["answer"]
    assert reply["sources"][0]["clarify"] is True

    fallback = _clarify_reply(None, "智能路由暂不可用")
    assert fallback["intent"] == "clarify"
    assert fallback["sources"][0]["error"] == "智能路由暂不可用"


def test_trend_days_supports_months():
    from app.services.agent import _trend_days

    assert _trend_days("最近3个月不良率走势") == 30
    assert _trend_days("最近 1 个月走势") == 30
    assert _trend_days("最近 14 天趋势") == 14


def test_route_trend_days_prefers_spec_period():
    from app.services.agent import _route_trend_days

    assert _route_trend_days({"period": "3个月"}, "坏账率这三个月的走势") == 30
    assert _route_trend_days({"period": "7天"}, "近几天如何") == 7


def test_extract_date_formats():
    from app.services.agent import extract_date

    assert extract_date("截止到20261209，不良率是多少") == "2026-12-09"
    assert extract_date("截至 2026/12/7 的数据") == "2026-12-07"
    assert extract_date("2026.12.06 的数据") == "2026-12-06"
    assert extract_date("2026-12-3") == "2026-12-03"
    assert extract_date("20261332") is None
    assert extract_date("单号20261209123") is None
    assert extract_date("没有日期") is None


def test_parse_biz_date_compact():
    from datetime import date

    from app.services.agent import parse_biz_date

    assert parse_biz_date("截止到20261209，不良率是多少") == "2026-12-09"
    assert parse_biz_date("截至2026-12-03的数据") == "2026-12-03"
    assert parse_biz_date("今天") == date.today().isoformat()


def test_normalize_metric_text():
    from app.services.agent import _normalize_metric_text

    assert _normalize_metric_text("不良贷款比例是多少") == "不良贷款率是多少"
    assert _normalize_metric_text("逾期的比率") == "逾期率"
    assert _normalize_metric_text("平均每笔借据金额") == "户均借据金额"
    assert _normalize_metric_text("笔均金额") == "户均金额"
    assert _normalize_metric_text("不良占比") == "不良率"


def test_match_metrics_fuzzy_names():
    from app.models import Metric
    from app.services.agent import _match_metrics, _normalize_metric_text

    metrics = [
        Metric(id=1, name="不良贷款率", code="NPL_RATE"),
        Metric(id=2, name="M1逾期率", code="M1_OD_RATE"),
        Metric(id=3, name="户均借据金额", code="AVG_LOAN_AMT"),
    ]
    matched = _match_metrics(metrics, _normalize_metric_text("不良贷款比例是多少"))
    assert [metric.name for metric in matched] == ["不良贷款率"]
    matched = _match_metrics(metrics, _normalize_metric_text("平均每笔借据金额多少"))
    assert [metric.name for metric in matched] == ["户均借据金额"]
    matched = _match_metrics(metrics, _normalize_metric_text("对比不良率和逾期率"))
    assert matched == []


def test_breakdown_skips_avg_metric_phrases():
    from app.services.agent import _wants_breakdown

    assert _wants_breakdown("平均每笔借据金额是多少") is False
    assert _wants_breakdown("户均借据金额多少") is False
    assert _wants_breakdown("按城市统计客户数量") is True
    assert _wants_breakdown("每个城市平均金额是多少") is True


def test_needs_llm_date(monkeypatch):
    from app.services import agent

    assert agent._needs_llm_date("截止到上季度末的不良率") is False
    monkeypatch.setattr(agent.settings, "llm_base_url", "http://mock")
    assert agent._needs_llm_date("截止到上季度末的不良率") is True
    assert agent._needs_llm_date("去年底的不良率") is True
    assert agent._needs_llm_date("截止到20261209的不良率") is False
    assert agent._needs_llm_date("昨天的不良率") is False
    assert agent._needs_llm_date("不良率是多少") is False
    assert agent._needs_llm_date("上季度末不良率", explicit="2026-12-03") is False


def test_llm_biz_date_validation(monkeypatch):
    from app.services import agent

    class _Resp:
        def __init__(self, content):
            self._content = content

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": self._content}}]}

    monkeypatch.setattr(agent.settings, "llm_base_url", "http://mock")
    monkeypatch.setattr(
        agent.httpx, "post", lambda *args, **kwargs: _Resp('{"biz_date": "2026-09-30"}')
    )
    assert agent._llm_biz_date("截止到上季度末") == "2026-09-30"
    monkeypatch.setattr(
        agent.httpx, "post", lambda *args, **kwargs: _Resp('{"biz_date": "2026-13-40"}')
    )
    assert agent._llm_biz_date("截止到上季度末") is None


@pytest.mark.parametrize(
    ("message", "months"),
    [
        ("近几个月不良率", 3),
        ("最近这几个月的不良率", 3),
        ("这三个月不良率走势", 3),
        ("最近 3 个月走势", 3),
        ("近半年不良率", 6),
        ("近一年不良率", 12),
        ("近一个月不良率", None),
        ("最近 7 天趋势", None),
        ("上半年不良率", None),
        ("近两年不良率", None),
    ],
)
def test_trend_months(message, months):
    from app.services.agent import _trend_months

    assert _trend_months(message) == months
