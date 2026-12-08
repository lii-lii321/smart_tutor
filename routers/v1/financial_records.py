import csv
import datetime
import io
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from middleware.auth import (
    TokenPayload,
    get_current_user,
    require_role,
    require_tenant_owner,
    tenant_scoped,
)
from models.domain import FinancialRecord, FinancialType, Order, Teacher
from models.schemas import (
    FinancialRecordResponse,
    FinancialSummaryResponse,
    TeacherFeeSummaryResponse,
)
from services.receipts import receipt_file, save_receipt

router = APIRouter(prefix="/api/v1/financial-records", tags=["财务"])

_TYPE_LABELS = {
    FinancialType.deposit_in: "定金收入",
    FinancialType.balance_in: "尾款收入",
    FinancialType.refund_out: "退款支出",
    FinancialType.forfeit: "定金没收",
}


def _apply_filters(
    query,
    record_type: FinancialType | None,
    start_date: datetime.date | None,
    end_date: datetime.date | None,
    order_id: int | None = None,
):
    """列表与导出共用的筛选逻辑；日期按自然日（含 end_date 当天）。

    order_id 供订单工作区深链查单笔订单台账；所有条件均为 ORM 列比较
    （参数绑定），跨租户隔离由调用方 tenant_scoped 先行强制。"""
    if record_type is not None:
        query = query.where(FinancialRecord.type == record_type)
    if order_id is not None:
        query = query.where(FinancialRecord.order_id == order_id)
    if start_date is not None:
        query = query.where(FinancialRecord.created_at >= start_date)
    if end_date is not None:
        query = query.where(FinancialRecord.created_at < end_date + datetime.timedelta(days=1))
    return query


@router.get("/", response_model=FinancialSummaryResponse)
async def list_financial_records(
    type: FinancialType | None = None,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
    order_id: int | None = None,
    page: int = 1,
    page_size: int = 50,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    # 连带订单科目/原始单号与教员姓名：对账时直接可读，不用猜内部 ID。
    # 教员用 outer join：线下成交录账没有平台教员（teacher_id 为空），
    # inner join 会把这类真实收入从台账里滤掉
    query = (
        select(FinancialRecord, Order.grade_subject, Order.raw_id, Teacher.name, Teacher.school)
        .join(Order, Order.id == FinancialRecord.order_id)
        .outerjoin(Teacher, Teacher.id == FinancialRecord.teacher_id)
    )
    query = tenant_scoped(query, payload, FinancialRecord.tenant_id)
    query = _apply_filters(query, type, start_date, end_date, order_id)

    query = query.order_by(FinancialRecord.created_at.desc(), FinancialRecord.id.desc())
    result = await db.execute(query.offset((page - 1) * page_size).limit(page_size))
    rows = result.all()
    records = [_build_record(row[0], row[1], row[2], row[3], row[4]) for row in rows]

    # 汇总口径：按日期范围与订单（若有）聚合，不随类型筛选收窄——
    # 顶部概览与类型 chip 上的金额始终是"该范围内四类齐全"的期间汇总
    totals_query = select(
        FinancialRecord.type,
        func.coalesce(func.sum(FinancialRecord.amount), 0).label("total"),
    ).group_by(FinancialRecord.type)
    totals_query = tenant_scoped(totals_query, payload, FinancialRecord.tenant_id)
    totals_query = _apply_filters(totals_query, None, start_date, end_date, order_id)
    totals = {t.value: Decimal("0") for t in FinancialType}
    for record_type, total in (await db.execute(totals_query)).all():
        totals[record_type.value] = Decimal(str(total))

    # 没收（forfeit）只是资金性质标注：该笔钱在确认定金时已计入 deposit_in，
    # 不再重复计入净额——否则教员违约没收会让净收入翻倍、与实收现金对不上。
    # 线下成交录账是真实收款，必须计入净额
    net_amount = (
        totals[FinancialType.deposit_in.value]
        + totals[FinancialType.balance_in.value]
        + totals[FinancialType.offline_deal_in.value]
        - totals[FinancialType.refund_out.value]
    )

    return FinancialSummaryResponse(
        deposit_in=float(totals[FinancialType.deposit_in.value]),
        balance_in=float(totals[FinancialType.balance_in.value]),
        refund_out=float(totals[FinancialType.refund_out.value]),
        forfeit=float(totals[FinancialType.forfeit.value]),
        offline_deal_in=float(totals[FinancialType.offline_deal_in.value]),
        net_amount=float(net_amount),
        records=records,
    )


@router.get("/mine/export")
async def export_my_fees(
    payload: TokenPayload = Depends(require_role("teacher")),
    db: AsyncSession = Depends(get_db),
):
    """教员导出自己的费用结算单（CSV，UTF-8 BOM）。
    按 id 升序 keyset 分批产出：老账号流水再多也不再一次性物化全量。"""
    base_query = (
        select(FinancialRecord)
        .where(FinancialRecord.teacher_id == payload.teacher_id)
        .order_by(FinancialRecord.id.asc())
    )

    filename = f"my-fees-{datetime.date.today().isoformat()}.csv"

    async def row_stream():
        # 与 orders.py 导出同款约束：生成器内用 get_db 的 session 依赖
        # FastAPI ≥0.106 的依赖退出时序（当前 pin fastapi==0.141.1），降级即坏
        header_buf = io.StringIO()
        header_buf.write("\ufeff")
        csv.writer(header_buf).writerow(["时间", "类型", "金额", "订单ID", "备注"])
        yield header_buf.getvalue()

        last_id = 0
        while True:
            records = (
                (await db.execute(base_query.where(FinancialRecord.id > last_id).limit(500)))
                .scalars()
                .all()
            )
            if not records:
                break
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            for record in records:
                last_id = record.id
                writer.writerow(
                    [
                        record.created_at.strftime("%Y-%m-%d %H:%M:%S")
                        if record.created_at
                        else "",
                        _TYPE_LABELS.get(record.type, record.type.value),
                        f"{record.amount:.2f}",
                        record.order_id,
                        record.remark or "",
                    ]
                )
            yield buffer.getvalue()
            if len(records) < 500:
                break

    return StreamingResponse(
        row_stream(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export")
async def export_financial_records(
    type: FinancialType | None = None,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
    order_id: int | None = None,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """按当前筛选条件导出 CSV（UTF-8 BOM，Excel 可直接打开）。
    按 id 升序 keyset 分批产出：内存不随台账规模增长，同步拼行只发生在 500 行/批内。"""
    query = (
        select(FinancialRecord, Order.grade_subject, Order.raw_id, Teacher.name)
        .join(Order, Order.id == FinancialRecord.order_id)
        .outerjoin(Teacher, Teacher.id == FinancialRecord.teacher_id)
    )
    query = tenant_scoped(query, payload, FinancialRecord.tenant_id)
    query = _apply_filters(query, type, start_date, end_date, order_id)

    def _record_lines(rows) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for row in rows:
            record, subject, raw_id, teacher_name = row[0], row[1], row[2], row[3]
            writer.writerow(
                [
                    record.id,
                    record.created_at.strftime("%Y-%m-%d %H:%M:%S") if record.created_at else "",
                    _TYPE_LABELS.get(record.type, record.type.value),
                    f"{record.amount:.2f}",
                    record.order_id,
                    subject or "",
                    raw_id or "",
                    record.teacher_id,
                    teacher_name or "",
                    record.remark or "",
                ]
            )
        return buffer.getvalue()

    filename = f"financial-records-{datetime.date.today().isoformat()}.csv"

    async def row_stream():
        # 与 orders.py 导出同款约束：生成器内用 get_db 的 session 依赖
        # FastAPI ≥0.106 的依赖退出时序（当前 pin fastapi==0.141.1），降级即坏
        header_buf = io.StringIO()
        header_buf.write("\ufeff")  # UTF-8 BOM：避免 Excel 打开中文乱码
        csv.writer(header_buf).writerow(
            [
                "记录ID",
                "时间",
                "类型",
                "金额",
                "订单ID",
                "订单科目",
                "原始单号",
                "教员ID",
                "教员姓名",
                "备注",
            ]
        )
        yield header_buf.getvalue()

        last_id = 0
        # 兜底行数上限：只防极端失控（如筛选条件写错全表导出），正常台账远小于此
        for _ in range(200000 // 500):
            rows = (
                await db.execute(
                    query.where(FinancialRecord.id > last_id)
                    .order_by(FinancialRecord.id.asc())
                    .limit(500)
                )
            ).all()
            if not rows:
                break
            last_id = rows[-1][0].id
            yield _record_lines(rows)
            if len(rows) < 500:
                break

    return StreamingResponse(
        row_stream(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _build_record(
    record: FinancialRecord,
    order_subject: str | None = None,
    order_raw_id: str | None = None,
    teacher_name: str | None = None,
    teacher_school: str | None = None,
) -> FinancialRecordResponse:
    return FinancialRecordResponse.model_validate(
        {
            "id": record.id,
            "order_id": record.order_id,
            "tenant_id": record.tenant_id,
            "teacher_id": record.teacher_id,
            "amount": float(record.amount),
            "type": record.type.value,
            "remark": record.remark,
            "operator_role": record.operator_role,
            "created_at": record.created_at,
            "order_subject": order_subject,
            "order_raw_id": order_raw_id,
            "teacher_name": teacher_name,
            "teacher_school": teacher_school,
            "raw_order_id": order_raw_id,  # 教员端结算单历史字段名，保持兼容
            "has_receipt": bool(record.receipt_path),
        }
    )


@router.get("/mine", response_model=TeacherFeeSummaryResponse)
async def my_fees(
    page: int = 1,
    page_size: int = 50,
    payload: TokenPayload = Depends(require_role("teacher")),
    db: AsyncSession = Depends(get_db),
):
    """
    教员结算单：我的费用流水与汇总（信息费为教员支出）。
    流水分页返回（page_size<=0 一律按默认页长 50 处理，不再支持全量）；
    汇总始终由 SQL 聚合，不随分页收窄。
    """
    page = max(1, page)
    page_size = 50 if page_size <= 0 else min(page_size, 100)
    totals_query = (
        select(FinancialRecord.type, func.coalesce(func.sum(FinancialRecord.amount), 0))
        .where(FinancialRecord.teacher_id == payload.teacher_id)
        .group_by(FinancialRecord.type)
    )
    totals = {t: Decimal("0") for t in FinancialType}
    for record_type, total in (await db.execute(totals_query)).all():
        totals[record_type] += Decimal(str(total))

    records_query = (
        select(FinancialRecord, Order.raw_id, Order.grade_subject, Teacher.name, Teacher.school)
        .join(Order, Order.id == FinancialRecord.order_id)
        .join(Teacher, Teacher.id == FinancialRecord.teacher_id)
        .where(FinancialRecord.teacher_id == payload.teacher_id)
        .order_by(FinancialRecord.created_at.desc(), FinancialRecord.id.desc())
    )
    records_query = records_query.offset((page - 1) * page_size).limit(page_size)
    rows = (await db.execute(records_query)).all()

    return TeacherFeeSummaryResponse(
        total_paid=float(totals[FinancialType.deposit_in] + totals[FinancialType.balance_in]),
        total_refunded=float(totals[FinancialType.refund_out]),
        total_forfeit=float(totals[FinancialType.forfeit]),
        records=[_build_record(r[0], r[2], r[1], r[3], r[4]) for r in rows],
    )


# ── 收款凭证（半线上化对账增强：转账截图挂到流水上） ──


@router.post("/{record_id}/receipt", response_model=FinancialRecordResponse)
async def upload_receipt(
    record_id: int,
    file: UploadFile,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：为某笔流水上传凭证（转账截图，≤5MB，png/jpg/webp）。
    幂等：重复上传覆盖旧凭证文件名（旧文件本体保留在盘上，流水留痕不删）。"""
    query = select(FinancialRecord).where(FinancialRecord.id == record_id)
    query = tenant_scoped(query, payload, FinancialRecord.tenant_id)
    record = (await db.execute(query)).scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="流水不存在")

    stored_name = await save_receipt(file)
    record.receipt_path = stored_name
    await db.commit()
    await db.refresh(record)
    return _build_record(record)


@router.get("/{record_id}/receipt")
async def read_receipt(
    record_id: int,
    payload: TokenPayload = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """凭证图片读取（鉴权）：本租户 B 端 / 流水归属教员本人 / 超管。
    不暴露静态路径——文件按随机名落盘，仅经此端点带权限读取。"""
    record = await db.get(FinancialRecord, record_id)
    if not record:
        raise HTTPException(status_code=404, detail="流水不存在")
    # 越权一律 404 不泄露存在性：教员看本人流水，B 端看本租户，超管全量
    is_owner_teacher = payload.role == "teacher" and record.teacher_id == payload.teacher_id
    is_scope_admin = payload.role != "teacher" and (
        payload.role == "super_admin" or record.tenant_id == payload.tenant_id
    )
    if not (is_owner_teacher or is_scope_admin):
        raise HTTPException(status_code=404, detail="流水不存在")
    if not record.receipt_path:
        raise HTTPException(status_code=404, detail="该流水暂无凭证")

    target = receipt_file(record.receipt_path)
    media_type = (
        "image/png"
        if target.suffix == ".png"
        else "image/webp"
        if target.suffix == ".webp"
        else "image/jpeg"
    )
    return FileResponse(target, media_type=media_type)
