# Report-Agent

金融风控报表智能体（MVP）：把数据库里的风控数据变成可配置的指标、定时报表和分级告警，并提供一个能查数、能生成报表的问答入口。

需求文档：[docs/requirements/金融风控报表智能体需求文档_V1.0.docx](docs/requirements/金融风控报表智能体需求文档_V1.0.docx)

## 功能

- 数据源管理：SQLite / MySQL / PostgreSQL，连接测试、密码加密存储、强制只读查询
- 表智能识别：元数据同步（表、字段、行数、注释），按客户/账户/借据/还款/逾期等主题自动打标，支持人工确认
- 指标配置：只读 SQL 口径、`${biz_date}` 日期占位符、指标试算、版本号、发布/停用、历史值
- 报表：组合指标生成快照、快照预览、Excel 导出
- 定时任务：Cron 配置、报表生成 / 告警巡检 / 元数据同步、立即执行、运行记录
- 告警：阈值/区间规则、P0-P3 分级、静默去重、恢复自动关闭、事件确认/关闭
- 通知：SMTP 邮件、企业微信机器人、微信公众号模板消息（个人微信无官方 API，不在范围内）
- 智能问答：新建会话先选数据库，覆盖 30+ 意图——按指标名取数、多轮追问、日级趋势与月度走势（近几个月/近半年）、环比/同比、月度环比曲线（内联 SVG 折线图）、多指标对比、指标列表与口径解释、生成/调整/查看报表及历史快照、告警列表/统计/巡检/处置、告警规则的新建/列表/启停/删除、定时任务的新建/列表/启停/删除/执行记录、表结构与数据预览、数据源/通知渠道/系统概况/操作日志查询、问候与帮助；规则未命中时走混合路由：大模型只做意图分类与实体抽取（JSON），置信度 ≥0.7 才分发，低置信或操作类意图反问澄清、不自动执行；确认是取数问题后才对所选库生成只读 NL2SQL。业务日期支持 `20261209`、`2026/12/7` 等明确写法，「上季度末」「去年底」等模糊日期由大模型归一化兜底。会话管理支持多会话并存：侧栏新建/切换/重命名/删除，消息与上下文持久化在配置库，刷新或重启后自动恢复最近会话，追问（如「那昨天呢」）由服务端按会话加载历史。意图目录见 `GET /api/agent/intents`
- 安全审计：API Key、凭据加密、SQL 白名单校验、写操作审计日志

## 快速开始

环境要求：Python 3.12+。Windows / Linux / macOS 均可，无需 Node.js。

```bash
python -m venv .venv
# Windows Git Bash
source .venv/Scripts/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate

pip install -r requirements.txt
python scripts/seed_demo.py
python scripts/seed_history.py
uvicorn app.main:app --reload
```

打开：

- 控制台：http://127.0.0.1:8000/
- API 文档：http://127.0.0.1:8000/docs

`seed_demo.py` 会生成 `data/demo_source.db` 演示风控库（客户、借据、还款、逾期表），并初始化 6 个指标、风控日报、2 条告警规则和 2 个定时任务；`seed_history.py` 按月回补 6 个月指标历史快照，用于环比曲线与历史对比（可重复执行，已有月份自动跳过）。

如果只想从零开始，跳过 seed 脚本，直接在控制台创建数据源即可。

### Docker

```bash
docker build -t report-agent .
docker run --rm -p 8000:8000 -v "${PWD}/data:/app/data" report-agent python scripts/seed_demo.py
docker run -p 8000:8000 -v "${PWD}/data:/app/data" report-agent
```

## 目录结构

```text
app/
  main.py              FastAPI 入口、审计中间件、静态控制台
  config.py            环境变量配置
  models.py            SQLAlchemy 数据模型（配置库）
  schemas.py           Pydantic 请求模型
  routers/             datasources / metadata / metrics / reports /
                       jobs / alerts / notifications / agent / system
  services/            connector、metadata、metrics、reports、
                       scheduler、alerts、notify、history、agent
  static/index.html    免构建单页控制台（表格 + 内联 SVG 折线图）
scripts/seed_demo.py   演示数据源 + 指标/报表/告警/任务初始化
scripts/seed_history.py 按月回补指标历史快照（环比曲线用）
tests/                 核心 SQL 守卫、告警比较、端到端 API 测试
docs/requirements/     PRD 原文
docs/技术方案与MVP说明.md  技术选型、数据模型、范围与差距
```

## 配置

复制 `.env.example` 为 `.env`（不提交到仓库），或直接设置环境变量。常用项：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `API_KEY` | 空 | 设置后所有 `/api` 请求需带 `X-API-Key`；生产必须设置 |
| `CONFIG_DB_URL` | `sqlite:///./data/report_agent.db` | 配置库地址，可换 MySQL/PostgreSQL |
| `SCHEDULER_ENABLED` | `1` | 是否启用进程内 APScheduler |
| `SECRET_KEY_FILE` | `./data/.secret.key` | 凭据加密密钥文件，首次启动自动生成 |
| `SQL_TIMEOUT_SECONDS` | `15` | 查询超时 |
| `SQL_MAX_ROWS` | `500` | 单次查询最大返回行数 |
| `LLM_BASE_URL` | 空 | OpenAI 兼容接口地址，用于问答兜底 NL2SQL |
| `LLM_API_KEY` | 空 | 大模型 API Key |
| `LLM_MODEL` | `deepseek-chat` | 模型名称 |

通知渠道的 SMTP、企微 webhook、公众号配置不放在环境变量里，在控制台「通知渠道」中维护，写入数据库时整体加密。

## 演示路径

1. 概览页确认数据源、指标、告警统计
2. 数据源页：查看「演示风控库」，点「测试」「同步识别」，查看表主题与置信度
3. 指标页：对「不良贷款率」点「试算」，选择业务日期查看 SQL 结果
4. 报表页：对「风控日报」生成快照、预览、导出 Excel
5. 定时任务页：立即执行「每日风控日报」或「每日告警巡检」
6. 告警页：查看事件，立即检查，确认/关闭事件
7. 智能问答页：左侧会话列表可新建/切换/重命名/删除，选数据库开始会话，问「昨天的不良贷款率是多少？」「那上月呢？」「不良贷款率环比」「不良贷款率环比曲线」「不良贷款率最近 7 天趋势」「对比不良贷款率和逾期率」「不良贷款率的定义是什么？」「有哪些指标？」「生成风控日报」「查看风控日报包含哪些指标」「风控日报最近生成记录」「执行告警巡检」「还有几条未处置告警？」「有哪些告警规则？」「停用不良率超阈值规则」「确认最新告警」「不良率超过 10% 就告警」「有哪些定时任务？」「最近任务执行记录」「查看借据表前 5 行」「借据表有哪些字段？」「系统运行状态」「每天早上 8 点生成风控日报」「最近3个月坏账率走势」「近几个月不良率走势」「不良贷款比例是多少（比例/比率自动归一为本行指标名）」「平均每笔借据金额是多少」「随便搞一下（低置信会反问澄清）」；刷新页面自动恢复最近会话，趋势与环比曲线会在答复内直接渲染折线图

## 测试

```bash
.venv/Scripts/python.exe -m pytest -q
```

测试使用 `data/test_config.db`，不会污染演示配置库。

## 安全与边界

- 数据源密码和通知渠道配置使用 Fernet 对称加密，密钥文件默认在 `data/.secret.key`（已 gitignore）
- 指标 SQL 只允许单条 `SELECT` / `WITH`，拦截分号多语句、注释和 DML/DDL；SQLite 连接额外启用 `PRAGMA query_only`
- 生产环境请使用数据库只读账号，并保证 `API_KEY`、HTTPS、反向代理访问控制到位
- MVP 为单 API Key 鉴权，未实现用户/角色/数据权限；定时任务为进程内调度，多副本部署前需改为独立调度器或分布式锁
- 微信仅支持公众号模板消息；个人微信没有官方发送 API

## 与 PRD 的差距

完整的「已实现 / 待实现」清单见 [docs/技术方案与MVP说明.md](docs/技术方案与MVP说明.md)。当前优先补齐：

1. RBAC、用户体系、字段脱敏与报表水印
2. 告警规则进阶能力（同比/环比/波动/连续 N 次/组合条件）与升级通知
3. 报表订阅、分享链接、PDF 导出、趋势图
4. 大模型辅助表识别、NL2SQL 审批与更严格的字段级权限
5. 独立调度/执行服务、失败重试、任务依赖

## License

内部示例项目，未声明开源许可证。
