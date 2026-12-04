import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.deps import require_api_key
from app.models import AuditLog
from app.routers import (
    agent,
    alerts,
    datasources,
    jobs,
    metadata,
    metrics,
    notifications,
    reports,
    system,
)
from app.services.scheduler import shutdown_scheduler, start_scheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
audit_logger = logging.getLogger("report_agent.audit")

Base.metadata.create_all(bind=engine)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    start_scheduler()
    yield
    shutdown_scheduler()


app = FastAPI(
    title="金融风控报表智能体 API",
    version=settings.version,
    description=(
        "报表智能体 MVP：数据源与表识别、指标配置、报表快照与 Excel 导出、"
        "定时任务、告警规则、邮件/企业微信/微信通知、智能问答。"
    ),
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def audit_writes(request: Request, call_next):
    response = await call_next(request)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith(
        "/api/"
    ):
        try:
            with SessionLocal() as db:
                db.add(
                    AuditLog(
                        actor=(request.headers.get("X-Actor") or "anonymous")[:100],
                        action=f"{request.method} {request.url.path}"[:100],
                        object_type=request.url.path[:200],
                        status_code=response.status_code,
                        ip=(request.client.host if request.client else "")[:100],
                    )
                )
                db.commit()
        except Exception:  # noqa: BLE001
            audit_logger.warning("审计日志写入失败", exc_info=True)
    return response


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok", "version": settings.version}


_auth = [Depends(require_api_key)]
app.include_router(datasources.router, prefix="/api", dependencies=_auth)
app.include_router(metadata.router, prefix="/api", dependencies=_auth)
app.include_router(metrics.router, prefix="/api", dependencies=_auth)
app.include_router(reports.router, prefix="/api", dependencies=_auth)
app.include_router(jobs.router, prefix="/api", dependencies=_auth)
app.include_router(alerts.router, prefix="/api", dependencies=_auth)
app.include_router(notifications.router, prefix="/api", dependencies=_auth)
app.include_router(agent.router, prefix="/api", dependencies=_auth)
app.include_router(system.router, prefix="/api", dependencies=_auth)

_static_dir = Path(__file__).parent / "static"
app.mount("/", StaticFiles(directory=str(_static_dir), html=True), name="ui")
