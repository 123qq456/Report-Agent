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
