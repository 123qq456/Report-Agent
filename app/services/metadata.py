"""数据库元数据同步与表主题识别。"""
from sqlalchemy import inspect, select

from app.models import DataSource, TableMeta
from app.services.connectors import build_engine
from app.utils import json_dumps, json_loads, now

SYSTEM_SCHEMAS = {
    "information_schema",
    "performance_schema",
    "mysql",
    "sys",
    "pg_catalog",
    "pg_toast",
}

THEME_KEYWORDS: dict[str, list[str]] = {
    "客户": ["customer", "cust", "客户", "party", "member", "user"],
    "账户": ["account", "acct", "账户", "card"],
    "借据": ["loan", "credit", "借据", "合同", "contract", "facility"],
    "还款": ["repay", "payment", "还款", "installment", "settle"],
    "逾期": ["overdue", "delinq", "dpd", "逾期", "m1", "m3"],
    "交易": ["trade", "trans", "交易", "order", "flow"],
    "额度": ["limit", "quota", "额度", "授信"],
    "担保": ["guarantee", "collateral", "担保", "mortgage", "pledge"],
    "催收": ["collection", "collect", "催收", "dunning"],
    "反欺诈": ["fraud", "blacklist", "黑名单", "risk", "欺诈"],
}


def guess_theme(table_name: str, comment: str, column_names: list[str]) -> tuple[str, float]:
    name_lower = (table_name or "").lower()
    comment_lower = (comment or "").lower()
    columns_lower = [c.lower() for c in column_names if c]
    best_theme, best_score = "其他", 0
    for theme, keywords in THEME_KEYWORDS.items():
        score = 0
        for keyword in keywords:
            kw = keyword.lower()
            if kw in name_lower:
                score += 4
            if kw and kw in comment_lower:
                score += 3
            if any(kw in column for column in columns_lower):
                score += 1
        if score > best_score:
            best_theme, best_score = theme, score
    confidence = 0.2 if best_score == 0 else min(0.95, 0.45 + 0.1 * best_score)
    return best_theme, round(confidence, 2)


def _row_count(engine, schema: str | None, table: str) -> int | None:
    preparer = engine.dialect.identifier_preparer
    quoted = preparer.quote(table)
    if schema:
        quoted = f"{preparer.quote_schema(schema)}.{quoted}"
    try:
        with engine.connect() as conn:
            return int(conn.exec_driver_sql(f"SELECT COUNT(*) FROM {quoted}").scalar() or 0)
    except Exception:  # noqa: BLE001
        return None


def _table_payload(engine, inspector, schema: str | None, table: str, table_type: str) -> dict:
    try:
        pk_columns = set(
            inspector.get_pk_constraint(table, schema=schema).get(
                "constrained_columns"
            )
            or []
        )
    except Exception:  # noqa: BLE001
        pk_columns = set()

    columns = []
    try:
        raw_columns = inspector.get_columns(table, schema=schema)
    except Exception:  # noqa: BLE001
        raw_columns = []
    for column in raw_columns:
        columns.append(
            {
                "name": column["name"],
                "type": str(column.get("type", "")),
                "nullable": bool(column.get("nullable", True)),
                "default": (
                    str(column["default"])
                    if column.get("default") is not None
                    else None
                ),
                "comment": column.get("comment") or "",
                "primary_key": column["name"] in pk_columns,
            }
        )

    comment = ""
    try:
        comment = inspector.get_table_comment(table, schema=schema).get("text") or ""
    except Exception:  # noqa: BLE001
        pass

    return {
        "schema_name": schema or "",
        "table_name": table,
        "table_type": table_type,
        "table_comment": comment,
        "columns_json": json_dumps(columns),
        "row_count": _row_count(engine, schema, table),
    }


def sync_metadata(db, ds: DataSource) -> dict:
    engine = build_engine(ds)
    try:
        inspector = inspect(engine)
        schemas: list[str | None] = [None]
        if ds.type != "sqlite":
            schemas = [
                schema
                for schema in inspector.get_schema_names()
                if schema not in SYSTEM_SCHEMAS
            ]

        seen: set[tuple[str, str]] = set()
        synced = 0
        for schema in schemas:
            try:
                tables = [
                    (name, "table") for name in inspector.get_table_names(schema=schema)
                ]
                tables += [
                    (name, "view") for name in inspector.get_view_names(schema=schema)
                ]
            except Exception:  # noqa: BLE001
                continue

            for table_name, table_type in tables:
                payload = _table_payload(
                    engine, inspector, schema, table_name, table_type
                )
                seen.add((payload["schema_name"], table_name))
                existing = db.execute(
                    select(TableMeta).where(
                        TableMeta.datasource_id == ds.id,
                        TableMeta.schema_name == payload["schema_name"],
                        TableMeta.table_name == table_name,
                    )
                ).scalar_one_or_none()
                if existing:
                    existing.table_type = payload["table_type"]
                    existing.table_comment = payload["table_comment"]
                    existing.columns_json = payload["columns_json"]
                    existing.row_count = payload["row_count"]
                    existing.updated_at = now()
                else:
                    db.add(
                        TableMeta(
                            datasource_id=ds.id,
                            theme="待识别",
                            **payload,
                        )
                    )
                synced += 1

        removed = 0
        for meta in db.execute(
            select(TableMeta).where(TableMeta.datasource_id == ds.id)
        ).scalars():
            if (meta.schema_name, meta.table_name) not in seen:
                db.delete(meta)
                removed += 1

        db.commit()
        return {"synced": synced, "removed": removed}
    finally:
        engine.dispose()


def identify_tables(db, datasource_id: int, force: bool = False) -> dict:
    tables = (
        db.execute(
            select(TableMeta).where(TableMeta.datasource_id == datasource_id)
        )
        .scalars()
        .all()
    )
    identified = 0
    low_confidence = 0
    themes: dict[str, int] = {}
    for table in tables:
        if table.confirmed and not force:
            themes[table.theme] = themes.get(table.theme, 0) + 1
            continue
        columns = json_loads(table.columns_json, [])
        names = [col.get("name", "") for col in columns if isinstance(col, dict)]
        theme, confidence = guess_theme(table.table_name, table.table_comment, names)
        table.theme = theme
        table.confidence = confidence
        if confidence < 0.6:
            low_confidence += 1
        themes[theme] = themes.get(theme, 0) + 1
        identified += 1
    db.commit()
    return {
        "identified": identified,
        "low_confidence": low_confidence,
        "themes": themes,
    }
