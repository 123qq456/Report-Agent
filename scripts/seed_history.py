"""按月回补指标历史快照。

用法（在仓库根目录）：
    python scripts/seed_history.py
    python scripts/seed_history.py --datasource 演示风控库 --months 6
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.database import SessionLocal  # noqa: E402
from app.models import DataSource  # noqa: E402
from app.services.history import backfill_metric_history  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="回补指标月度历史快照")
    parser.add_argument("--datasource", default="演示风控库", help="数据源名称")
    parser.add_argument("--months", type=int, default=6, help="回补的完整月份数")
    args = parser.parse_args()

    with SessionLocal() as db:
        datasource = db.execute(
            select(DataSource).where(DataSource.name == args.datasource)
        ).scalar_one_or_none()
        if datasource is None:
            names = [
                item.name
                for item in db.execute(select(DataSource)).scalars().all()
            ]
            print(f"未找到数据源「{args.datasource}」，现有：{names}")
            return 1
        created = backfill_metric_history(db, datasource, args.months)
    print(f"已回补 {len(created)} 条月度快照")
    for item in created:
        print(f"- {item['biz_date']} {item['metric']} {item['value']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
