# 技术方案与 MVP 说明

对应需求文档：[金融风控报表智能体需求文档_V1.0](requirements/金融风控报表智能体需求文档_V1.0.docx)

## 1. 结论：可以进入开发

需求文档已经具备开发启动条件：角色、功能清单（约 70 条 FR，含 P0/P1/P2）、指标库、页面清单、权限矩阵、验收标准和分期计划都比较完整。

但要把它从「需求文档」变成「施工图」，还需要补齐四类决策：技术栈、数据模型、接口契约、外部依赖。本仓库把前两项和接口契约落成了可运行代码，外部依赖在文末列出，需要业务方确认后即可按 PRD 继续迭代。

当前仓库是 **MVP 骨架 + 可演示闭环**，不是生产可直接上线版本：

- 已跑通：数据源 → 元数据/表识别 → 指标试算 → 报表快照/Excel → 定时任务 → 告警检查 → 通知渠道 → 智能问答
- 已内置：凭据加密、只读 SQL 守卫、API Key、写操作审计、演示数据、端到端测试
- 待补齐：RBAC/数据权限、告警进阶规则、报表订阅/PDF、多副本调度、微信服务号外的其它渠道等（见第 9 节）

## 2. 关键技术与取舍

| 决策 | 选择 | 理由 |
| --- | --- | --- |
| 后端 | Python 3.12 + FastAPI | 与数据/风控生态匹配，OpenAPI 自带交互文档，开发速度快 |
| 配置库 | SQLAlchemy + SQLite（可切 MySQL/PG） | 单机演示零依赖；`CONFIG_DB_URL` 可平滑切换生产库 |
| 调度 | APScheduler（进程内） | MVP 简单；多副本上线时替换为独立调度服务/分布式锁 |
| 前端 | 原生 HTML/CSS/JS 单页 | 环境无 Node，免构建；满足内部演示，后续可替换 Vue/React |
| 查询安全 | 单条 SELECT 校验 + 只读连接 | 比单纯正则更可靠；SQLite 使用 `PRAGMA query_only`，生产建议只读账号 |
| 凭据 | Fernet 对称加密 + 本地密钥文件 | 避免明文落库；生产可接 KMS/Vault |
| 通知 | SMTP / 企微 webhook / 公众号模板消息 | 覆盖 PRD 主渠道；个人微信无官方 API，明确排除 |
| 智能体 | 规则路由优先 + 可选 LLM NL2SQL | 指标问答稳定可控；大模型只作为兜底，输出仍过 SQL 守卫 |
| 测试 | pytest + FastAPI TestClient | 覆盖 SQL 守卫、告警比较和完整 API 链路 |

## 3. 系统架构

```text
┌─────────────────────────────┐
│ 浏览器控制台 / 外部调用方      │
│ REST + X-API-Key            │
└──────────────┬──────────────┘
               │
┌──────────────▼──────────────┐
│ FastAPI                     │
│  routers/                   │
│  ├─ datasources / metadata  │
│  ├─ metrics / reports       │
│  ├─ jobs / alerts           │
│  ├─ notifications / agent   │
│  └─ system                  │
│                             │
│  services/                  │
│  ├─ connectors  只读查询     │
│  ├─ metadata    同步/识别    │
│  ├─ metrics     试算/历史    │
│  ├─ reports     快照/Excel   │
│  ├─ scheduler   Cron        │
│  ├─ alerts      比较/恢复    │
│  ├─ notify      邮件/企微/微信│
│  └─ agent       规则 + NL2SQL│
└──────┬───────────┬──────────┘
       │           │
┌──────▼─────┐ ┌───▼──────────────┐
│ 配置库      │ │ 业务数据源         │
│ SQLite/MySQL│ │ SQLite/MySQL/PG  │
│ /PostgreSQL │ │ （只读账号）       │
└────────────┘ └──────────────────┘
```

部署形态：单进程即可演示；生产建议 API 与调度器分进程/分服务，配置库换 MySQL/PostgreSQL。

## 4. 数据模型

配置库共 13 张表：

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `datasources` | type、host、port、database、username、password_enc | 数据源连接，密码加密 |
| `table_meta` | datasource_id、schema、table_name、columns_json、theme、confidence、confirmed | 元数据与主题识别结果 |
| `metrics` | datasource_id、code、sql_template、unit、decimals、status、version | 指标口径，SQL 只读 |
| `metric_values` | metric_id、biz_date、value、raw_json | 每次试算/报表/告警落库的历史值 |
| `reports` | name、metric_ids_json、layout | 报表定义 |
| `report_snapshots` | report_id、biz_date、payload_json、trigger | 不可变快照，支撑导出与对比 |
| `jobs` | type、cron、target_id、enabled、last_status | 定时任务定义 |
| `job_runs` | job_id、status、message、detail_json | 执行记录 |
| `alert_rules` | metric_id、operator、threshold1/2、level、channels_json、silence_minutes | 告警规则 |
| `alert_events` | rule_id、value、status、level、acked_by | 告警事件 |
| `notification_channels` | type、config_enc | 邮件/企微/微信配置，整体加密 |
| `notification_logs` | channel_id、event_id、status、error | 发送结果 |
| `audit_logs` | actor、action、object_type、status_code、ip | 写操作审计 |

指标与数据源绑定；报表通过指标 ID 列表组合；告警规则绑定单个指标。表级/字段级数据权限尚未建模。

## 5. 核心流程

### 5.1 元数据同步与表识别

1. 通过 SQLAlchemy Inspector 读取 schema、表、视图、字段、主键、注释、行数
2. 按 `(datasource_id, schema, table_name)` UPSERT，删除已消失的表
3. 主题识别用关键词加权：表名命中 +4、注释 +3、字段命中 +1，输出主题和置信度
4. 人工确认后 `confirmed=true`，后续重新识别默认不覆盖（`force=true` 可强制）

### 5.2 指标试算

1. 校验 SQL 模板：仅 `SELECT`/`WITH`、无注释、无分号多语句、无 DML/DDL
2. `${biz_date}` 替换为校验过的 `YYYY-MM-DD` 字面量，其它参数做类型限制与转义
3. 通过数据源引擎执行，限制超时和最大行数
4. 取首行首个数值作为指标主值；可返回多列/多行用于明细展示
5. 试算不持久化；报表/告警/问答会把结果写入 `metric_values`

### 5.3 报表生成与导出

1. 遍历报表绑定的指标，逐个计算
2. 单指标失败不影响整张报表，该项标记为 `error`
3. 生成 JSON payload 存入 `report_snapshots`（含生成时间、数据日期、数值、趋势）
4. Excel 用 openpyxl 生成，包含指标明细和元数据两个 sheet

### 5.4 告警检查

1. 支持 `gt/ge/lt/le/eq/between` 六种比较
2. 指标无数据时跳过；有已有未关闭事件时去重；静默期内不重复触发
3. 触发时创建 `alert_events`，按规则绑定渠道发送通知，发送结果逐渠道记录
4. 指标恢复时自动关闭未关闭事件，并发一条恢复通知（若配置了渠道）
5. 支持人工确认/关闭事件

### 5.5 智能问答

1. 先做规则路由：识别指标名/编码、报表生成意图、告警查询意图
2. 指标问题走固化 SQL，回答附 SQL 来源
3. 无法匹配且配置了 `LLM_BASE_URL` 时，把已同步表结构交给大模型生成单条 SELECT，经同一 SQL 守卫后执行
4. 大模型调用失败不影响规则问答；结果附 SQL 与数据源来源

## 6. 接口

启动后访问 `/docs` 查看完整 OpenAPI。主要资源：

- `POST /api/datasources`、`POST /api/datasources/{id}/test`、`POST /api/datasources/{id}/sync`
- `GET /api/metadata/tables`、`POST /api/metadata/tables/{id}/confirm`
- `POST /api/metrics`、`POST /api/metrics/{id}/trial`、`POST /api/metrics/{id}/status`
- `POST /api/reports/{id}/generate`、`GET /api/reports/snapshots/{id}/excel`
- `POST /api/jobs`、`POST /api/jobs/{id}/run`
- `POST /api/alerts/rules`、`POST /api/alerts/check`、`POST /api/alerts/events/{id}/ack`
- `POST /api/notifications/channels`、`POST /api/notifications/channels/{id}/test`
- `POST /api/agent/chat`
- `GET /api/system/health`、`GET /api/system/stats`、`GET /api/system/audit`

统一鉴权：设置 `API_KEY` 后，请求头带 `X-API-Key`。写操作审计通过 `X-Actor` 记录操作人。

## 7. 安全设计

- 数据源密码、通知渠道配置使用 Fernet 加密，密钥文件不入库、不进 Git
- 所有业务查询强制只读 SQL 守卫；SQLite 连接启用 `PRAGMA query_only=ON`
- 查询超时、最大行数限制；错误信息截断，避免泄漏连接细节
- API Key 可选启用；MVP 未实现用户/角色，生产必须加 RBAC 和 HTTPS
- 写操作审计异步落库，失败不影响主请求；尚未实现审计日志保留策略与只读审计查询权限

## 8. 与 PRD 的对照

图例：✅ 已实现；◐ 部分实现；○ 未实现。

| PRD 模块 | 状态 | 当前实现 | 主要缺口 |
| --- | --- | --- | --- |
| 4.1 数据源管理 | ◐ | 连接配置、测试、加密、只读、超时/行数、按需健康检查 | 数据源分组、数据源级权限、定时健康检查任务 |
| 4.2 表智能识别 | ◐ | 全量/重复同步、规则主题识别、置信度、人工确认、行数、字段/注释 | 增量同步、自然语言搜表、ER 关系、敏感字段、表画像、Schema 变更监控 |
| 4.3 指标配置 | ◐ | 分类、SQL 口径、`${biz_date}`、试算、版本、发布/停用、历史值 | 可视化口径、模板、血缘、除零/空值规则、审批 |
| 4.4 报表 | ◐ | 指标组合、快照、预览、Excel、按卡片/表格布局字段 | 图表、PDF、水印、订阅、分享链接、异常高亮、快照对比 |
| 4.5 定时任务 | ◐ | Cron、三类任务、启停、立即执行、运行记录 | 依赖、重试、补数、并发限制、任务失败告警 |
| 4.6 告警规则 | ◐ | 六种比较、P0-P3、静默去重、恢复关闭、确认/关闭、测试 | 同比/环比/波动/连续 N 次/组合条件、升级、告警模板管理 |
| 4.7 通知渠道 | ◐ | SMTP、企微机器人、公众号模板消息、渠道管理、测试、发送日志 | 企微应用消息、发送重试/限流、模板配置 UI、退订 |
| 4.8 智能体 | ◐ | 指标问答、报表生成、告警汇总、可选 NL2SQL、来源展示 | 多轮会话、权限继承、字段级溯源、问题澄清 |
| 4.9 安全审计 | ◐ | API Key、加密、SQL 守卫、写审计 | RBAC、数据权限、脱敏、水印、审计保留 ≥180 天策略 |
| 4.10 系统管理 | ◐ | 健康、统计、审计查询 | 用户/角色管理、备份恢复、系统参数页 |

结论：作为内部智能体比赛/演示版本，P0 主链路已可操作；作为生产系统，第 9 节清单中的 P0 缺口仍需补齐。

## 9. 后续迭代建议（4-6 周）

第 1-2 周：RBAC 与数据权限

- 用户/角色/权限表，登录态（JWT 或会话）
- 报表、指标、数据源的操作权限与数据源级可见性
- 审计日志查询权限、保留策略

第 2-3 周：告警与通知补齐

- 同比/环比/波动率/连续 N 次/组合条件
- 告警升级、认领、备注、恢复通知模板
- 通知重试、限流、模板管理；联调真实 SMTP/企微/公众号

第 3-4 周：报表能力

- 趋势图（按 `metric_values`）、异常高亮、快照对比
- PDF 导出、水印、订阅推送、分享链接
- 字段脱敏与导出权限

第 4-6 周：智能化与工程化

- 大模型辅助表主题识别、NL2SQL 审核/回放、答案溯源
- 独立调度服务/任务队列、失败重试、任务依赖
- 配置库切 MySQL/PG、Docker Compose、监控告警、备份

## 10. 上线前需要确认的外部依赖

1. 大模型供应商与数据出境/合规要求（是否允许把表结构发给第三方）
2. SMTP 服务器、发件账号、收件组
3. 企业微信：群机器人 webhook，还是企微应用消息（需要 corpid/secret/agentid）
4. 微信：公众号类型（服务号/订阅号）、模板 ID、openid 获取方式
5. 生产数据库只读账号、网络策略、查询超时与并发上限
6. 部署拓扑：单机、容器平台、是否需要多副本与外部调度
7. 认证方式：API Key 是否足够，是否需要对接 SSO/LDAP
8. 数据保留：指标历史、快照、审计日志保留周期

## 11. 本地验证

```bash
python -m venv .venv
source .venv/Scripts/activate
pip install -r requirements.txt
python scripts/seed_demo.py
pytest -q
uvicorn app.main:app --reload
```

已验证：SQL 守卫、日期/参数渲染、告警比较、数据源→同步→指标试算→报表导出→告警→任务→问答的 API 全链路。
