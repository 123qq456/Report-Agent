from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import DataSource, TableMeta
from app.schemas import TableConfirmIn
from app.serializers import table_out
from app.services.metadata import identify_tables

router = APIRouter(prefix="/metadata", tags=["元数据"])


@router.get("/tables")
def list_tables(
    datasource_id: int | None = None,
    theme: str | None = None,
    confirmed: bool | None = None,
    db: Session = Depends(get_db),
):
    query = select(TableMeta)
    if datasource_id is not None:
        query = query.where(TableMeta.datasource_id == datasource_id)
    if theme:
        query = query.where(TableMeta.theme == theme)
    if confirmed is not None:
        query = query.where(TableMeta.confirmed.is_(confirmed))
    tables = db.execute(
        query.order_by(TableMeta.datasource_id, TableMeta.theme, TableMeta.table_name)
    ).scalars().all()
    return [table_out(table) for table in tables]


@router.post("/tables/{table_id}/confirm")
def confirm_table(
    table_id: int, payload: TableConfirmIn, db: Session = Depends(get_db)
):
    table = db.get(TableMeta, table_id)
    if table is None:
        raise HTTPException(status_code=404, detail="表不存在")
    table.theme = payload.theme
    table.confirmed = payload.confirmed
    db.commit()
    db.refresh(table)
    return table_out(table)


@router.post("/{datasource_id}/identify")
def identify(
    datasource_id: int,
    force: bool = False,
    db: Session = Depends(get_db),
):
    datasource = db.get(DataSource, datasource_id)
    if datasource is None:
        raise HTTPException(status_code=404, detail="数据源不存在")
    return identify_tables(db, datasource_id, force=force)


@router.get("/summary")
def summary(datasource_id: int | None = None, db: Session = Depends(get_db)):
    query = select(TableMeta)
    if datasource_id is not None:
        query = query.where(TableMeta.datasource_id == datasource_id)
    tables = db.execute(query).scalars().all()
    themes: dict[str, int] = {}
    for table in tables:
        themes[table.theme] = themes.get(table.theme, 0) + 1
    return {
        "total": len(tables),
        "confirmed": sum(1 for table in tables if table.confirmed),
        "themes": themes,
    }
