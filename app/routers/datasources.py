from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import DataSource, Metric, TableMeta
from app.schemas import DataSourceIn, DataSourceUpdate
from app.security import encrypt_text
from app.serializers import datasource_out, table_out
from app.services.connectors import test_connection
from app.services.metadata import identify_tables, sync_metadata
from app.utils import json_dumps

router = APIRouter(prefix="/datasources", tags=["数据源"])


def _get(db: Session, datasource_id: int) -> DataSource:
    datasource = db.get(DataSource, datasource_id)
    if datasource is None:
        raise HTTPException(status_code=404, detail="数据源不存在")
    return datasource


@router.post("")
def create_datasource(payload: DataSourceIn, db: Session = Depends(get_db)):
    exists = db.execute(
        select(DataSource).where(DataSource.name == payload.name)
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(status_code=409, detail="数据源名称已存在")
    datasource = DataSource(
        name=payload.name,
        type=payload.type,
        host=payload.host,
        port=payload.port,
        database=payload.database,
        username=payload.username,
        password_enc=encrypt_text(payload.password),
        options_json=json_dumps(payload.options),
        enabled=payload.enabled,
    )
    db.add(datasource)
    db.commit()
    db.refresh(datasource)
    return datasource_out(datasource)


@router.get("")
def list_datasources(db: Session = Depends(get_db)):
    items = db.execute(select(DataSource).order_by(DataSource.id)).scalars().all()
    return [datasource_out(item) for item in items]


@router.get("/{datasource_id}")
def get_datasource(datasource_id: int, db: Session = Depends(get_db)):
    return datasource_out(_get(db, datasource_id))


@router.put("/{datasource_id}")
def update_datasource(
    datasource_id: int, payload: DataSourceUpdate, db: Session = Depends(get_db)
):
    datasource = _get(db, datasource_id)
    data = payload.model_dump(exclude_unset=True)
    if "name" in data:
        duplicate = db.execute(
            select(DataSource).where(
                DataSource.name == data["name"], DataSource.id != datasource_id
            )
        ).scalar_one_or_none()
        if duplicate:
            raise HTTPException(status_code=409, detail="数据源名称已存在")
    if "password" in data:
        datasource.password_enc = encrypt_text(data.pop("password") or "")
    if "options" in data:
        datasource.options_json = json_dumps(data.pop("options") or {})
    for key, value in data.items():
        setattr(datasource, key, value)
    db.commit()
    db.refresh(datasource)
    return datasource_out(datasource)


@router.delete("/{datasource_id}")
def delete_datasource(datasource_id: int, db: Session = Depends(get_db)):
    datasource = _get(db, datasource_id)
    used = db.execute(
        select(Metric).where(Metric.datasource_id == datasource_id)
    ).first()
    if used:
        raise HTTPException(status_code=409, detail="该数据源下仍有指标，无法删除")
    db.delete(datasource)
    db.commit()
    return {"ok": True}


@router.post("/{datasource_id}/test")
def test_datasource(datasource_id: int, db: Session = Depends(get_db)):
    datasource = _get(db, datasource_id)
    return test_connection(datasource)


@router.post("/{datasource_id}/sync")
def sync_datasource(datasource_id: int, db: Session = Depends(get_db)):
    datasource = _get(db, datasource_id)
    try:
        synced = sync_metadata(db, datasource)
        identified = identify_tables(db, datasource.id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)[:500]) from exc
    return {"sync": synced, "identify": identified}


@router.get("/{datasource_id}/tables")
def list_tables(
    datasource_id: int,
    theme: str | None = None,
    confirmed: bool | None = None,
    db: Session = Depends(get_db),
):
    _get(db, datasource_id)
    query = select(TableMeta).where(TableMeta.datasource_id == datasource_id)
    if theme:
        query = query.where(TableMeta.theme == theme)
    if confirmed is not None:
        query = query.where(TableMeta.confirmed.is_(confirmed))
    tables = db.execute(query.order_by(TableMeta.theme, TableMeta.table_name)).scalars().all()
    return [table_out(table) for table in tables]
