"""报表快照生成与 Excel 导出。"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import select

from app.models import Metric, Report, ReportSnapshot
from app.services.metrics import compute_metric, trend_values
from app.utils import (
    default_biz_date,
    json_dumps,
    json_loads,
    now,
    valid_date,
)


def generate_snapshot(
    db, report: Report, biz_date: str | None = None, trigger: str = "manual"
) -> ReportSnapshot:
    biz_date = valid_date(biz_date or default_biz_date())
    metric_ids = json_loads(report.metric_ids_json, [])
    items = []
    for metric_id in metric_ids:
        metric = db.get(Metric, metric_id)
        if metric is None:
            items.append(
                {
                    "metric_id": metric_id,
                    "name": f"指标#{metric_id}",
                    "status": "error",
                    "error": "指标不存在",
                }
            )
            continue
        try:
            result = compute_metric(db, metric, biz_date, persist=True)
            items.append(
                {
                    "metric_id": metric.id,
                    "name": metric.name,
                    "code": metric.code,
                    "unit": metric.unit,
                    "decimals": metric.decimals,
                    "direction": metric.direction,
                    "value": result["value"],
                    "status": "ok" if result["value"] is not None else "empty",
                    "trend": trend_values(db, metric.id, biz_date),
                    "sql": result["sql"],
                }
            )
        except Exception as exc:  # noqa: BLE001
            items.append(
                {
                    "metric_id": metric.id,
                    "name": metric.name,
                    "code": metric.code,
                    "unit": metric.unit,
                    "status": "error",
                    "error": str(exc)[:300],
                }
            )

    payload = {
        "report": {"id": report.id, "name": report.name},
        "biz_date": biz_date,
        "generated_at": now().isoformat(timespec="seconds"),
        "items": items,
    }
    snapshot = ReportSnapshot(
        report_id=report.id,
        biz_date=biz_date,
        trigger=trigger,
        payload_json=json_dumps(payload),
    )
    db.add(snapshot)
    db.commit()
    db.refresh(snapshot)
    return snapshot


def latest_snapshot(db, report_id: int) -> ReportSnapshot | None:
    return db.execute(
        select(ReportSnapshot)
        .where(ReportSnapshot.report_id == report_id)
        .order_by(ReportSnapshot.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def snapshot_to_excel(snapshot: ReportSnapshot) -> bytes:
    payload = json_loads(snapshot.payload_json, {})
    report_name = payload.get("report", {}).get("name", f"报表#{snapshot.report_id}")

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "风控报表"
    sheet["A1"] = report_name
    sheet["A1"].font = Font(size=14, bold=True)
    sheet["A2"] = f"数据日期：{snapshot.biz_date}    生成时间：{payload.get('generated_at', '')}"
    sheet["A2"].font = Font(size=10, color="666666")

    headers = ["序号", "指标名称", "指标编码", "数值", "单位", "状态", "说明"]
    header_fill = PatternFill("solid", fgColor="1F4E79")
    for index, header in enumerate(headers, start=1):
        cell = sheet.cell(row=4, column=index, value=header)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")

    for offset, item in enumerate(payload.get("items", []), start=1):
        row = 4 + offset
        note = item.get("error", "")
        sheet.cell(row=row, column=1, value=offset)
        sheet.cell(row=row, column=2, value=item.get("name", ""))
        sheet.cell(row=row, column=3, value=item.get("code", ""))
        value = item.get("value")
        if isinstance(value, (int, float)):
            raw_decimals = item.get("decimals")
            decimals = int(4 if raw_decimals is None else raw_decimals)
            pretty = f"{value:,.{decimals}f}"
        else:
            pretty = "" if value is None else str(value)
        sheet.cell(row=row, column=4, value=pretty)
        sheet.cell(row=row, column=5, value=item.get("unit", ""))
        sheet.cell(row=row, column=6, value=item.get("status", ""))
        sheet.cell(row=row, column=7, value=note)

    widths = [6, 24, 18, 16, 10, 10, 40]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[chr(64 + index)].width = width

    meta = workbook.create_sheet("元数据")
    meta.append(["报表", report_name])
    meta.append(["数据日期", snapshot.biz_date])
    meta.append(["生成时间", payload.get("generated_at", "")])
    meta.append(["快照 ID", snapshot.id])
    meta.append(["触发方式", snapshot.trigger])
    meta.column_dimensions["A"].width = 14
    meta.column_dimensions["B"].width = 40

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
