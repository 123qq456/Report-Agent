from typing import Literal

from pydantic import BaseModel, Field


class DataSourceIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    type: Literal["sqlite", "mysql", "postgresql"]
    database: str = Field(min_length=1, max_length=500)
    host: str = ""
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str = ""
    password: str = ""
    options: dict = Field(default_factory=dict)
    enabled: bool = True


class DataSourceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    type: Literal["sqlite", "mysql", "postgresql"] | None = None
    database: str | None = None
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    options: dict | None = None
    enabled: bool | None = None


class TableConfirmIn(BaseModel):
    theme: str = Field(min_length=1, max_length=50)
    confirmed: bool = True


class MetricIn(BaseModel):
    datasource_id: int
    name: str = Field(min_length=1, max_length=100)
    code: str = Field(min_length=1, max_length=50, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    category: str = "通用"
    description: str = ""
    sql_template: str = Field(min_length=1)
    unit: str = ""
    decimals: int = Field(default=4, ge=0, le=10)
    direction: Literal["up_is_good", "down_is_good", "none"] = "none"
    dimensions: list[str] = Field(default_factory=list)


class MetricUpdate(BaseModel):
    datasource_id: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=100)
    code: str | None = Field(
        default=None, min_length=1, max_length=50, pattern=r"^[A-Za-z][A-Za-z0-9_]*$"
    )
    category: str | None = None
    description: str | None = None
    sql_template: str | None = None
    unit: str | None = None
    decimals: int | None = Field(default=None, ge=0, le=10)
    direction: Literal["up_is_good", "down_is_good", "none"] | None = None
    dimensions: list[str] | None = None


class MetricTrialIn(BaseModel):
    biz_date: str | None = None
    params: dict = Field(default_factory=dict)


class MetricStatusIn(BaseModel):
    status: Literal["draft", "published", "offline"]


class ReportIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = ""
    metric_ids: list[int] = Field(default_factory=list)
    layout: Literal["cards", "table"] = "cards"


class ReportUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None
    metric_ids: list[int] | None = None
    layout: Literal["cards", "table"] | None = None


class GenerateIn(BaseModel):
    biz_date: str | None = None


class JobIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    type: Literal["report", "alert_check", "metadata_sync"]
    cron: str = Field(min_length=5, max_length=100)
    target_id: int | None = None
    enabled: bool = True


class JobUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    type: Literal["report", "alert_check", "metadata_sync"] | None = None
    cron: str | None = Field(default=None, min_length=5, max_length=100)
    target_id: int | None = None
    enabled: bool | None = None


class AlertRuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    metric_id: int
    operator: Literal["gt", "ge", "lt", "le", "eq", "between"]
    threshold1: float
    threshold2: float | None = None
    level: Literal["P0", "P1", "P2", "P3"] = "P2"
    channels: list[int] = Field(default_factory=list)
    silence_minutes: int = Field(default=60, ge=0, le=10080)
    enabled: bool = True
    description: str = ""


class AlertRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    metric_id: int | None = None
    operator: Literal["gt", "ge", "lt", "le", "eq", "between"] | None = None
    threshold1: float | None = None
    threshold2: float | None = None
    level: Literal["P0", "P1", "P2", "P3"] | None = None
    channels: list[int] | None = None
    silence_minutes: int | None = Field(default=None, ge=0, le=10080)
    enabled: bool | None = None
    description: str | None = None


class AlertCheckIn(BaseModel):
    biz_date: str | None = None
    rule_ids: list[int] | None = None


class EventActionIn(BaseModel):
    actor: str = "system"


class ChannelIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    type: Literal["email", "wecom", "wechat"]
    config: dict = Field(default_factory=dict)
    enabled: bool = True


class ChannelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    type: Literal["email", "wecom", "wechat"] | None = None
    config: dict | None = None
    enabled: bool | None = None


class ChannelTestIn(BaseModel):
    subject: str = "测试通知"
    content: str = "这是一条来自报表智能体的测试消息。"


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    biz_date: str | None = None
    datasource_id: int | None = None
    session_id: int | None = None
    history: list[ChatTurn] = Field(default_factory=list, max_length=20)


class ChatSessionIn(BaseModel):
    title: str | None = Field(default=None, max_length=100)
    datasource_id: int | None = None


class ChatSessionPatch(BaseModel):
    title: str = Field(min_length=1, max_length=100)
