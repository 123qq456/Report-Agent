"""数据源连接与只读 SQL 执行。"""
import time
from pathlib import Path
from urllib.parse import quote, quote_plus

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine

from app.config import settings
from app.models import DataSource
from app.security import decrypt_text
from app.utils import json_loads, jsonable, valid_date

_FORBIDDEN = (
    "insert",
    "update",
    "delete",
    "drop",
    "alter",
    "create",
    "truncate",
    "grant",
    "revoke",
    "attach",
    "detach",
    "pragma",
    "vacuum",
    "replace",
    "merge",
    "call",
    "exec",
    "execute",
    "into",
    "lock",
)

_VERSION_SQL = {
    "sqlite": "SELECT sqlite_version()",
    "mysql": "SELECT VERSION()",
    "postgresql": "SELECT version()",
}


def build_engine(ds: DataSource) -> Engine:
    options = json_loads(ds.options_json, {})
    if ds.type == "sqlite":
        path = Path(ds.database).expanduser()
        if not path.is_absolute():
            path = path.resolve()
        if not path.exists():
            raise ValueError(f"SQLite 文件不存在：{ds.database}")
        engine = create_engine(
            f"sqlite:///{path.as_posix()}",
            connect_args={"timeout": settings.sql_timeout},
            pool_pre_ping=True,
            future=True,
        )

        @event.listens_for(engine, "connect")
        def _sqlite_readonly(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA query_only = ON")
            cursor.close()

        return engine

    password = decrypt_text(ds.password_enc)
    user = quote_plus(ds.username or "")
    auth = f"{user}:{quote_plus(password)}@" if user else ""
    host = ds.host or "127.0.0.1"
    database = quote(ds.database, safe="")

    if ds.type == "mysql":
        port = ds.port or 3306
        charset = options.get("charset", "utf8mb4")
        url = f"mysql+pymysql://{auth}{host}:{port}/{database}?charset={quote(charset)}"
        return create_engine(
            url,
            pool_pre_ping=True,
            pool_recycle=3600,
            connect_args={
                "connect_timeout": min(10, settings.sql_timeout),
                "read_timeout": settings.sql_timeout,
                "write_timeout": settings.sql_timeout,
            },
            future=True,
        )

    if ds.type == "postgresql":
        port = ds.port or 5432
        url = f"postgresql+psycopg2://{auth}{host}:{port}/{database}"
        return create_engine(
            url,
            pool_pre_ping=True,
            connect_args={
                "connect_timeout": min(10, settings.sql_timeout),
                "options": f"-c statement_timeout={settings.sql_timeout * 1000}",
            },
            future=True,
        )

    raise ValueError(f"不支持的数据源类型：{ds.type}")


def validate_readonly_sql(sql: str) -> str:
    """仅允许单条只读查询，阻断多语句、注释和 DML/DDL。"""
    if not sql or not sql.strip():
        raise ValueError("SQL 不能为空")
    normalized = sql.strip()
    if normalized.endswith(";"):
        normalized = normalized[:-1].rstrip()
    if not normalized:
        raise ValueError("SQL 不能为空")
    if ";" in normalized:
        raise ValueError("只允许单条 SQL，不能包含分号")
    lowered = normalized.lower()
    if "--" in lowered or "/*" in lowered:
        raise ValueError("SQL 中不允许使用注释")
    if not (lowered.startswith("select") or lowered.startswith("with")):
        raise ValueError("仅允许 SELECT / WITH 查询")
    for keyword in _FORBIDDEN:
        if keyword in lowered:
            import re

            if re.search(rf"\b{keyword}\b", lowered):
                raise ValueError(f"SQL 包含禁止的关键字：{keyword}")
    return normalized


def render_sql(template: str, biz_date: str, params: dict | None = None) -> str:
    """将 ${biz_date}、${xxx} 安全替换为字面量。"""
    values: dict = dict(params or {})
    values["biz_date"] = valid_date(biz_date)

    def _replace(match) -> str:
        key = match.group(1)
        if key not in values:
            raise ValueError(f"缺少模板参数：${{{key}}}")
        value = values[key]
        if isinstance(value, bool):
            return "1" if value else "0"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, str):
            escaped = value.replace("'", "''")
            wrapped = (
                match.start() > 0
                and match.string[match.start() - 1] == "'"
                and match.end() < len(match.string)
                and match.string[match.end()] == "'"
            )
            return escaped if wrapped else "'" + escaped + "'"
        raise ValueError(f"参数 {key} 类型不支持")

    import re

    rendered = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", _replace, template)
    if "${" in rendered:
        raise ValueError("SQL 中存在未替换的模板变量")
    return validate_readonly_sql(rendered)


def test_connection(ds: DataSource) -> dict:
    engine = None
    try:
        engine = build_engine(ds)
        with engine.connect() as conn:
            version = conn.exec_driver_sql(_VERSION_SQL[ds.type]).scalar()
        return {"ok": True, "version": str(version)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:500]}
    finally:
        if engine is not None:
            engine.dispose()


def execute_readonly(ds: DataSource, sql: str, max_rows: int | None = None) -> dict:
    safe_sql = validate_readonly_sql(sql)
    limit = max_rows or settings.max_rows
    engine = build_engine(ds)
    started = time.perf_counter()
    try:
        with engine.connect() as conn:
            result = conn.exec_driver_sql(safe_sql)
            columns = list(result.keys())
            fetched = result.fetchmany(limit + 1)
            truncated = len(fetched) > limit
            rows = [[jsonable(value) for value in row] for row in fetched[:limit]]
        return {
            "columns": columns,
            "rows": rows,
            "truncated": truncated,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "sql": safe_sql,
        }
    finally:
        engine.dispose()
