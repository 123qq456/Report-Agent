"""生成演示数据源（SQLite）并初始化配置库。

用法（在仓库根目录）：
    python scripts/seed_demo.py
"""
import os
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
import random

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.models import (  # noqa: E402
    AlertRule,
    DataSource,
    Job,
    Metric,
    NotificationChannel,
    Report,
)
from app.security import encrypt_text  # noqa: E402
from app.services.alerts import evaluate_rules  # noqa: E402
from app.services.metadata import identify_tables, sync_metadata  # noqa: E402
from app.services.reports import generate_snapshot  # noqa: E402
from app.utils import (  # noqa: E402
    default_biz_date,
    json_dumps,
)

SOURCE_PATH = ROOT / "data" / "demo_source.db"
RELATIVE_SOURCE = "data/demo_source.db"


def build_source_database() -> None:
    SOURCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    random.seed(42)
    conn = sqlite3.connect(SOURCE_PATH)
    try:
        conn.executescript(
            """
            DROP TABLE IF EXISTS customers;
            DROP TABLE IF EXISTS loans;
            DROP TABLE IF EXISTS repayments;
            DROP TABLE IF EXISTS overdue_records;

            CREATE TABLE customers (
                id INTEGER PRIMARY KEY,
                customer_no TEXT,
                name TEXT,
                city TEXT,
                created_at TEXT
            );
            CREATE TABLE loans (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER,
                product TEXT,
                amount REAL,
                balance REAL,
                status TEXT,
                overdue_days INTEGER,
                disb_date TEXT,
                due_date TEXT
            );
            CREATE TABLE repayments (
                id INTEGER PRIMARY KEY,
                loan_id INTEGER,
                amount REAL,
                paid_at TEXT
            );
            CREATE TABLE overdue_records (
                id INTEGER PRIMARY KEY,
                loan_id INTEGER,
                overdue_days INTEGER,
                overdue_amount REAL,
                stat_date TEXT
            );
            """
        )

        cities = ["杭州", "宁波", "温州", "绍兴", "嘉兴", "金华"]
        customers = [
            (
                index,
                f"C{index:06d}",
                f"演示客户{index:03d}",
                random.choice(cities),
                f"2025-{random.randint(1, 12):02d}-{random.randint(1, 28):02d}",
            )
            for index in range(1, 41)
        ]
        conn.executemany(
            "INSERT INTO customers VALUES (?, ?, ?, ?, ?)", customers
        )

        products = ["个人消费贷", "小微经营贷", "住房按揭", "汽车分期"]
        loans = []
        for index in range(1, 61):
            customer_id = random.randint(1, 40)
            product = random.choice(products)
            amount = round(random.uniform(5, 50) * 10000, 2)
            balance = round(amount * random.uniform(0.35, 1.0), 2)
            overdue_days = 0
            status = "NORMAL"
            if index % 17 == 0:
                overdue_days = 120
                status = "BAD"
            elif index % 11 == 0:
                overdue_days = random.randint(31, 89)
                status = "OVERDUE"
            elif index % 7 == 0:
                overdue_days = random.randint(1, 30)
                status = "OVERDUE"
            disb_date = date(2024, 1, 1) + timedelta(days=random.randint(0, 540))
            due_date = disb_date + timedelta(days=random.choice([180, 365, 720]))
            loans.append(
                (
                    index,
                    customer_id,
                    product,
                    amount,
                    balance,
                    status,
                    overdue_days,
                    disb_date.isoformat(),
                    due_date.isoformat(),
                )
            )
        conn.executemany("INSERT INTO loans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", loans)

        repayments = []
        repayment_id = 1
        for loan in loans:
            loan_id, _customer_id, _product, _amount, balance = loan[:5]
            repayment_amount = round(min(balance * random.uniform(0.1, 0.5), 20000), 2)
            paid_at = date(2025, 6, 1) + timedelta(days=random.randint(0, 400))
            repayments.append(
                (repayment_id, loan_id, repayment_amount, paid_at.isoformat())
            )
            repayment_id += 1
        conn.executemany("INSERT INTO repayments VALUES (?, ?, ?, ?)", repayments)

        overdue = []
        overdue_id = 1
        for loan in loans:
            loan_id = loan[0]
            overdue_days = loan[6]
            balance = loan[4]
            if overdue_days > 0:
                overdue.append(
                    (
                        overdue_id,
                        loan_id,
                        overdue_days,
                        balance,
                        "2026-11-30",
                    )
                )
                overdue_id += 1
        conn.executemany(
            "INSERT INTO overdue_records VALUES (?, ?, ?, ?, ?)", overdue
        )
        conn.commit()
    finally:
        conn.close()


def get_or_create(db, model, filters: dict, defaults: dict):
    instance = db.execute(select(model).filter_by(**filters)).scalar_one_or_none()
    if instance is not None:
        return instance, False
    instance = model(**filters, **defaults)
    db.add(instance)
    db.flush()
    return instance, True


def seed_metadata() -> None:
    Base.metadata.create_all(bind=engine)
    biz_date = default_biz_date()
    with SessionLocal() as db:
        email_channel, _ = get_or_create(
            db,
            NotificationChannel,
            {"name": "演示邮件"},
            {
                "type": "email",
                "config_enc": encrypt_text(
                    json_dumps(
                        {
                            "smtp_host": "smtp.example.com",
                            "smtp_port": 465,
                            "use_ssl": True,
                            "username": "demo@example.com",
                            "password": "demo-password",
                            "from_addr": "demo@example.com",
                            "to_addrs": ["risk-team@example.com"],
                        }
                    )
                ),
                "enabled": False,
            },
        )
        wecom_channel, _ = get_or_create(
            db,
            NotificationChannel,
            {"name": "演示企业微信"},
            {
                "type": "wecom",
                "config_enc": encrypt_text(
                    json_dumps(
                        {
                            "webhook_url": (
                                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
                                "?key=demo-key"
                            )
                        }
                    )
                ),
                "enabled": False,
            },
        )

        datasource, _ = get_or_create(
            db,
            DataSource,
            {"name": "演示风控库"},
            {
                "type": "sqlite",
                "database": RELATIVE_SOURCE,
                "enabled": True,
            },
        )

        metric_defs = [
            {
                "name": "不良贷款率",
                "code": "NPL_RATE",
                "category": "资产质量",
                "unit": "%",
                "decimals": 2,
                "direction": "down_is_good",
                "description": "不良贷款余额 / 各项贷款余额，按五级分类口径演示。",
                "sql_template": (
                    "SELECT ROUND(100.0 * SUM(CASE WHEN status = 'BAD' OR "
                    "overdue_days >= 90 THEN balance ELSE 0 END) / "
                    "NULLIF(SUM(balance), 0), 4) AS npl_rate\n"
                    "FROM loans\n"
                    "WHERE disb_date <= '${biz_date}'"
                ),
            },
            {
                "name": "M1逾期率",
                "code": "M1_OVERDUE_RATE",
                "category": "资产质量",
                "unit": "%",
                "decimals": 2,
                "direction": "down_is_good",
                "description": "逾期 1-30 天贷款余额占比。",
                "sql_template": (
                    "SELECT ROUND(100.0 * SUM(CASE WHEN overdue_days BETWEEN 1 "
                    "AND 30 THEN balance ELSE 0 END) / NULLIF(SUM(balance), 0), 4)\n"
                    "FROM loans\n"
                    "WHERE disb_date <= '${biz_date}'"
                ),
            },
            {
                "name": "不良贷款余额",
                "code": "NPL_BALANCE",
                "category": "资产质量",
                "unit": "万元",
                "decimals": 2,
                "direction": "down_is_good",
                "description": "五级分类为不良的贷款余额，单位万元。",
                "sql_template": (
                    "SELECT ROUND(SUM(CASE WHEN status = 'BAD' OR overdue_days >= 90 "
                    "THEN balance ELSE 0 END) / 10000.0, 2)\n"
                    "FROM loans\n"
                    "WHERE disb_date <= '${biz_date}'"
                ),
            },
            {
                "name": "在贷余额",
                "code": "LOAN_BALANCE",
                "category": "规模",
                "unit": "万元",
                "decimals": 2,
                "direction": "up_is_good",
                "description": "全部在贷贷款余额，单位万元。",
                "sql_template": (
                    "SELECT ROUND(SUM(balance) / 10000.0, 2)\n"
                    "FROM loans\n"
                    "WHERE disb_date <= '${biz_date}'"
                ),
            },
            {
                "name": "在贷客户数",
                "code": "CUSTOMER_COUNT",
                "category": "规模",
                "unit": "户",
                "decimals": 0,
                "direction": "up_is_good",
                "description": "有在贷借据的去重客户数。",
                "sql_template": (
                    "SELECT COUNT(DISTINCT customer_id)\n"
                    "FROM loans\n"
                    "WHERE disb_date <= '${biz_date}'"
                ),
            },
            {
                "name": "户均借据金额",
                "code": "AVG_LOAN_AMOUNT",
                "category": "规模",
                "unit": "万元",
                "decimals": 2,
                "direction": "none",
                "description": "平均单笔借据金额，单位万元。",
                "sql_template": (
                    "SELECT ROUND(AVG(amount) / 10000.0, 2)\n"
                    "FROM loans\n"
                    "WHERE disb_date <= '${biz_date}'"
                ),
            },
        ]

        metrics = {}
        for definition in metric_defs:
            metric, _ = get_or_create(
                db,
                Metric,
                {"code": definition["code"]},
                {
                    "datasource_id": datasource.id,
                    "name": definition["name"],
                    "category": definition["category"],
                    "description": definition["description"],
                    "sql_template": definition["sql_template"],
                    "unit": definition["unit"],
                    "decimals": definition["decimals"],
                    "direction": definition["direction"],
                    "status": "published",
                },
            )
            metrics[definition["code"]] = metric

        report, created = get_or_create(
            db,
            Report,
            {"name": "风控日报"},
            {
                "description": "资产质量与规模核心指标日报",
                "metric_ids_json": json_dumps(
                    [metrics[code].id for code in metrics]
                ),
            },
        )

        get_or_create(
            db,
            AlertRule,
            {"name": "不良率超阈值"},
            {
                "metric_id": metrics["NPL_RATE"].id,
                "operator": "gt",
                "threshold1": 3.0,
                "level": "P1",
                "channels_json": json_dumps([email_channel.id, wecom_channel.id]),
                "silence_minutes": 120,
                "description": "不良贷款率超过 3% 触发。",
            },
        )
        get_or_create(
            db,
            AlertRule,
            {"name": "M1逾期率超阈值"},
            {
                "metric_id": metrics["M1_OVERDUE_RATE"].id,
                "operator": "gt",
                "threshold1": 8.0,
                "level": "P2",
                "channels_json": json_dumps([wecom_channel.id]),
                "silence_minutes": 120,
                "description": "M1 逾期率超过 8% 触发。",
            },
        )

        get_or_create(
            db,
            Job,
            {"name": "每日风控日报"},
            {
                "type": "report",
                "cron": "0 8 * * *",
                "target_id": report.id,
                "enabled": True,
            },
        )
        get_or_create(
            db,
            Job,
            {"name": "每日告警巡检"},
            {
                "type": "alert_check",
                "cron": "10 8 * * *",
                "target_id": None,
                "enabled": True,
            },
        )
        db.commit()

        sync_metadata(db, datasource)
        identified = identify_tables(db, datasource.id)
        print(f"[表识别] {identified}")

        from app.models import ReportSnapshot

        if db.execute(
            select(ReportSnapshot).where(ReportSnapshot.report_id == report.id)
        ).first() is None:
            snapshot = generate_snapshot(db, report, biz_date)
            print(f"[报表] 已生成快照 #{snapshot.id}（{biz_date}）")

        results = evaluate_rules(db, biz_date)
        firing = [item for item in results if item.get("status") == "firing"]
        print(f"[告警] 检查 {len(results)} 条规则，触发 {len(firing)} 条")


def main() -> None:
    build_source_database()
    print(f"[数据源] 已重建 {SOURCE_PATH}")
    seed_metadata()
    print("完成。启动服务：uvicorn app.main:app --reload")
    print("演示入口：http://127.0.0.1:8000/")


if __name__ == "__main__":
    main()
