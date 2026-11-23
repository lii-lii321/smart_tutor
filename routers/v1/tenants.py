"""
老板端：中介账号与邀请码管理。
"""
import datetime
import secrets
import string
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db, seed_demo_data
from middleware.auth import TokenPayload, require_role, require_tenant_owner, tenant_scoped
from models.domain import (
    Application,
    ApplicationStatus,
    FinancialRecord,
    FinancialType,
    Notification,
    Order,
    OrderStatus,
    Teacher,
    TeacherResume,
    Tenant,
    TenantTeacherBlacklist,
)
from models.schemas import (
    BlacklistCreateRequest,
    BlacklistItem,
    BlacklistStatusItem,
    DemoCountsResponse,
    DemoDataResponse,
    DemoTeacherResponse,
    MyTeacherItem,
    OkResponse,
    OwnerFunnelStats,
    OwnerStatsResponse,
    OwnerTenantRankItem,
    TeacherAdminItem,
    TeacherBanRequest,
    TeacherVerificationReviewRequest,
    TenantAdminResponse,
    TenantCreateRequest,
    TenantRoiSummary,
    TenantStatusUpdate,
)
from services.auth import hash_password_async
from services.credit import teacher_credit_map
from services.tenant_lifecycle import delete_teacher_cascade, delete_tenant_cascade
from services.verify_materials import verify_file
from utils.clock import utcnow
from utils.db import rowcount

router = APIRouter(prefix="/api/v1/tenants", tags=["中介管理"])


def _generate_invite_code(length: int = 8) -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _generate_password(length: int = 10) -> str:
    # 去掉易混淆字符，方便老板线下口头转达给中介
    alphabet = "23456789abcdefghjkmnpqrstuvwxyz"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _demo_resume_fields(
    resumes_by_teacher: dict[int, TeacherResume], teacher_id: int
) -> tuple[str | None, str | None]:
    """演示教员的默认简历字段：无简历时保持响应面字段为 None（不缺键）。"""
    resume = resumes_by_teacher.get(teacher_id)
    return (
        resume.teaching_subjects if resume else None,
        resume.teaching_grades if resume else None,
    )


async def _build_demo_data(db: AsyncSession) -> DemoDataResponse:
    tenant_result = await db.execute(select(Tenant).order_by(Tenant.created_at.desc()))
    tenants = tenant_result.scalars().all()

    teacher_result = await db.execute(select(Teacher).order_by(Teacher.created_at.desc()))
    teachers = teacher_result.scalars().all()
    teacher_ids = [teacher.id for teacher in teachers]

    resumes_by_teacher: dict[int, TeacherResume] = {}
    if teacher_ids:
        resume_result = await db.execute(
            select(TeacherResume)
            .where(TeacherResume.teacher_id.in_(teacher_ids))
            .order_by(TeacherResume.is_default.desc(), TeacherResume.created_at.desc())
        )
        for resume in resume_result.scalars().all():
            resumes_by_teacher.setdefault(resume.teacher_id, resume)

    resume_count = await db.scalar(select(func.count()).select_from(TeacherResume))

    demo_teachers: list[DemoTeacherResponse] = []
    for teacher in teachers:
        teaching_subjects, teaching_grades = _demo_resume_fields(resumes_by_teacher, teacher.id)
        demo_teachers.append(DemoTeacherResponse(
            id=teacher.id,
            name=teacher.name,
            phone=teacher.phone,
            school=teacher.school,
            major=teacher.major,
            grade=teacher.grade,
            highlights=teacher.highlights,
            teaching_subjects=teaching_subjects,
            teaching_grades=teaching_grades,
        ))

    return DemoDataResponse(
        counts=DemoCountsResponse(
            tenants=len(tenants),
            teachers=len(teachers),
            resumes=resume_count or 0,
        ),
        # from_attributes 校验器从 ORM 对象逐字段构造响应模型，显式声明边界
        tenants=[TenantAdminResponse.model_validate(t) for t in tenants],
        teachers=demo_teachers,
    )


@router.get("/", response_model=list[TenantAdminResponse])
async def list_tenants(
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Tenant).order_by(Tenant.created_at.desc()))
    return result.scalars().all()


@router.get("/demo-data", response_model=DemoDataResponse)
async def get_demo_data(
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    return await _build_demo_data(db)


@router.post("/seed-demo", response_model=DemoDataResponse)
async def seed_demo(
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    await seed_demo_data()
    return await _build_demo_data(db)


@router.post("/", response_model=TenantAdminResponse)
async def create_tenant(
    body: TenantCreateRequest,
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    invite_code = body.invite_code or _generate_invite_code()
    for _ in range(5):
        existing = await db.execute(select(Tenant).where(Tenant.invite_code == invite_code))
        if not existing.scalar_one_or_none():
            break
        if body.invite_code:
            raise HTTPException(status_code=409, detail="该邀请码已存在")
        invite_code = _generate_invite_code()
    else:
        raise HTTPException(status_code=500, detail="邀请码生成失败，请重试")

    plain_password = body.password or _generate_password()
    tenant = Tenant(
        tenant_name=body.tenant_name,
        invite_code=invite_code,
        contact_wechat=body.contact_wechat,
        is_active=True,
        password_hash=await hash_password_async(plain_password),
    )
    db.add(tenant)
    try:
        await db.flush()
    except IntegrityError as e:
        # 邀请码 uk 约束兜底：上方查重与插入之间并发生成同一邀请码时转 409 而非 500
        raise HTTPException(status_code=409, detail="该邀请码已存在") from e
    # created_at 是 server_default：flush 后未回读，MySQL 下响应序列化会触发
    # 懒加载 IO 报 MissingGreenlet（SQLite 测试环境不触发，上线彩排实测抓出）
    await db.refresh(tenant)

    response = TenantAdminResponse.model_validate(tenant)
    response.initial_password = plain_password
    return response


@router.post("/{tenant_id}/reset-password", response_model=TenantAdminResponse)
async def reset_tenant_password(
    tenant_id: int,
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """老板重置中介登录密码，新密码明文仅本次返回，请立即转达中介。"""
    tenant = await db.get(Tenant, tenant_id)
    if not tenant:
        raise HTTPException(status_code=404, detail="中介不存在")

    plain_password = _generate_password()
    tenant.password_hash = await hash_password_async(plain_password)
    # 已签发的旧 token 立即失效
    tenant.token_valid_after = utcnow()
    await db.flush()

    response = TenantAdminResponse.model_validate(tenant)
    response.initial_password = plain_password
    return response


@router.patch("/{tenant_id}/status", response_model=TenantAdminResponse)
async def update_tenant_status(
    tenant_id: int,
    body: TenantStatusUpdate,
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    tenant = await db.get(Tenant, tenant_id)
    if not tenant:
        raise HTTPException(status_code=404, detail="中介不存在")
    tenant.is_active = body.is_active
    await db.flush()
    return tenant


@router.delete("/teachers/{teacher_id}", response_model=OkResponse)
async def delete_teacher(
    teacher_id: int,
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """老板端：彻底删除教员账号及全部关联数据，释放手机号供重新注册。
    订单是中介资产保留不动。不可恢复。"""
    teacher = await db.get(Teacher, teacher_id)
    if not teacher:
        raise HTTPException(status_code=404, detail="教员不存在")
    await delete_teacher_cascade(db, teacher_id)
    await db.flush()
    return {"ok": True}


@router.delete("/{tenant_id}", response_model=OkResponse)
async def delete_tenant(
    tenant_id: int,
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """老板端：删除中介及其名下全部业务数据（订单/投递/流水/知识库等）。
    教员是平台全局资产，保留。不可恢复——前端二次确认后调用。"""
    tenant = await db.get(Tenant, tenant_id)
    if not tenant:
        raise HTTPException(status_code=404, detail="中介不存在")
    await delete_tenant_cascade(db, tenant_id)
    await db.flush()
    return {"ok": True}


@router.get("/stats", response_model=OwnerStatsResponse)
async def owner_stats(
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """老板端经营看板：平台规模、资金总览、投递漏斗与中介排行。"""
    tenant_count = await db.scalar(select(func.count()).select_from(Tenant)) or 0
    active_tenant_count = await db.scalar(
        select(func.count()).select_from(Tenant).where(Tenant.is_active.is_(True))
    ) or 0
    teacher_count = await db.scalar(select(func.count()).select_from(Teacher)) or 0
    banned_teacher_count = await db.scalar(
        select(func.count()).select_from(Teacher).where(Teacher.is_banned.is_(True))
    ) or 0

    order_rows = (await db.execute(
        select(Order.status, func.count())
        .group_by(Order.status)
    )).all()
    orders_by_status = {status: int(count) for status, count in order_rows}

    fin_rows = (await db.execute(
        select(FinancialRecord.type, func.coalesce(func.sum(FinancialRecord.amount), 0))
        .group_by(FinancialRecord.type)
    )).all()
    fin_by_type = {ftype: Decimal(str(total)) for ftype, total in fin_rows}

    app_rows = (await db.execute(
        select(Application.status, func.count())
        .group_by(Application.status)
    )).all()
    apps_by_status = {status: int(count) for status, count in app_rows}

    # 漏斗按"历史到达过该阶段"统计（快照口径会在成交后丢失中间阶段）
    funnel_shortlisted = await db.scalar(
        select(func.count()).select_from(Application).where(Application.shortlisted_at.is_not(None))
    ) or 0
    funnel_deposit = await db.scalar(
        select(func.count()).select_from(Application).where(Application.deposit_paid_at.is_not(None))
    ) or 0

    # 中介排行：订单与投递按租户聚合，GMV = 定金 + 尾款
    order_tenant_rows = (await db.execute(
        select(Order.tenant_id, Order.status, func.count())
        .group_by(Order.tenant_id, Order.status)
    )).all()
    app_tenant_rows = (await db.execute(
        select(Application.tenant_id, func.count())
        .group_by(Application.tenant_id)
    )).all()
    gmv_tenant_rows = (await db.execute(
        select(FinancialRecord.tenant_id, func.coalesce(func.sum(FinancialRecord.amount), 0))
        .where(FinancialRecord.type.in_((FinancialType.deposit_in, FinancialType.balance_in)))
        .group_by(FinancialRecord.tenant_id)
    )).all()
    tenants = (await db.execute(select(Tenant).order_by(Tenant.created_at.desc()))).scalars().all()

    per_tenant_orders: dict[int, dict[str, int]] = {}
    for tenant_id, status, count in order_tenant_rows:
        per_tenant_orders.setdefault(tenant_id, {"total": 0})
        per_tenant_orders[tenant_id]["total"] += int(count)
        per_tenant_orders[tenant_id][status.value] = int(count)
    per_tenant_apps = {tenant_id: int(count) for tenant_id, count in app_tenant_rows}
    per_tenant_gmv = {tenant_id: float(total) for tenant_id, total in gmv_tenant_rows}

    ranking = []
    for tenant in tenants:
        stats = per_tenant_orders.get(tenant.id, {})
        ranking.append(OwnerTenantRankItem(
            tenant_id=tenant.id,
            tenant_name=tenant.tenant_name,
            invite_code=tenant.invite_code,
            is_active=tenant.is_active,
            orders_total=stats.get("total", 0),
            orders_recruiting=stats.get(OrderStatus.recruiting.value, 0),
            orders_completed=stats.get(OrderStatus.completed.value, 0),
            applications_total=per_tenant_apps.get(tenant.id, 0),
            gmv=round(per_tenant_gmv.get(tenant.id, 0.0), 2),
        ))
    ranking.sort(key=lambda item: (-item.gmv, -item.orders_completed))

    return OwnerStatsResponse(
        tenant_count=int(tenant_count),
        active_tenant_count=int(active_tenant_count),
        teacher_count=int(teacher_count),
        banned_teacher_count=int(banned_teacher_count),
        orders_recruiting=orders_by_status.get(OrderStatus.recruiting, 0),
        orders_trial=orders_by_status.get(OrderStatus.trial_in_progress, 0),
        orders_completed=orders_by_status.get(OrderStatus.completed, 0),
        orders_archived=orders_by_status.get(OrderStatus.archived, 0),
        gmv_total=float(fin_by_type.get(FinancialType.deposit_in, 0) + fin_by_type.get(FinancialType.balance_in, 0)),
        refund_total=float(fin_by_type.get(FinancialType.refund_out, 0)),
        forfeit_total=float(fin_by_type.get(FinancialType.forfeit, 0)),
        funnel=OwnerFunnelStats(
            applications_total=sum(apps_by_status.values()),
            shortlisted=int(funnel_shortlisted),
            deposit_paid=int(funnel_deposit),
            completed=apps_by_status.get(ApplicationStatus.completed, 0),
        ),
        ranking=ranking,
    )


@router.get("/me/roi-summary", response_model=TenantRoiSummary)
async def my_roi_summary(
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """
    中介工作台「本月为你」：当月录单、投递、成交与资金流水聚合（UTC 自然月口径）。
    super_admin 访问时返回全平台汇总。
    """
    now = utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    is_boss = payload.role == "super_admin"
    order_scope = [] if is_boss else [Order.tenant_id == payload.tenant_id]
    app_scope = [] if is_boss else [Application.tenant_id == payload.tenant_id]
    fin_scope = [] if is_boss else [FinancialRecord.tenant_id == payload.tenant_id]

    orders_imported = await db.scalar(
        select(func.count()).select_from(Order).where(*order_scope, Order.created_at >= month_start)
    ) or 0
    applications_received = await db.scalar(
        select(func.count()).select_from(Application).where(*app_scope, Application.applied_at >= month_start)
    ) or 0
    # 成交口径：本月支付尾款（无独立 completed_at，尾款是成交前的最后一笔资金动作）
    deals_completed = await db.scalar(
        select(func.count()).select_from(Application).where(*app_scope, Application.balance_paid_at >= month_start)
    ) or 0
    teacher_pool = await db.scalar(
        select(func.count(func.distinct(Application.teacher_id))).where(*app_scope)
    ) or 0

    totals = {ftype: Decimal("0") for ftype in FinancialType}
    fin_rows = (await db.execute(
        select(FinancialRecord.type, func.coalesce(func.sum(FinancialRecord.amount), 0))
        .where(*fin_scope, FinancialRecord.created_at >= month_start)
        .group_by(FinancialRecord.type)
    )).all()
    for ftype, total in fin_rows:
        totals[ftype] = Decimal(str(total))

    # 与财务台账口径一致：没收只是资金性质标注（确认定金时已计入收入），不重复计入净额
    net_amount = (
        totals[FinancialType.deposit_in]
        + totals[FinancialType.balance_in]
        - totals[FinancialType.refund_out]
    )

    return TenantRoiSummary(
        month=month_start.strftime("%Y-%m"),
        orders_imported=int(orders_imported),
        applications_received=int(applications_received),
        deals_completed=int(deals_completed),
        deposit_in=float(totals[FinancialType.deposit_in]),
        balance_in=float(totals[FinancialType.balance_in]),
        refund_out=float(totals[FinancialType.refund_out]),
        forfeit=float(totals[FinancialType.forfeit]),
        net_amount=float(net_amount),
        teacher_pool=int(teacher_pool),
    )


@router.get("/my-teachers", response_model=list[MyTeacherItem])
async def my_teachers(
    page: int = 1,
    page_size: int = 0,
    payload=Depends(require_role("tenant_admin", "super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """
    中介教员管理：与本租户发生过投递关系的教员档案 + 黑名单状态。
    page_size 缺省 0 表示全量返回（与前端现行调用兼容）；传正值时 SQL 分页，上限 200。
    """
    if page_size > 0:
        page = max(1, page)
        page_size = min(max(1, page_size), 200)
    items = await _collect_my_teachers(db, payload, page=page, page_size=page_size)
    return items


async def _collect_my_teachers(
    db: AsyncSession,
    payload,
    *,
    page: int = 0,
    page_size: int = 0,
) -> list[MyTeacherItem]:
    # page_size>0 时 limit/offset 下沉到 SQL，黑名单与信用聚合也只对本页教员做，
    # 避免"每页都付全量物化代价"（与 /applications/mine 等列表契约一致）。
    # page_size=0（CSV 导出）保持全量语义。
    query = (
        select(
            Teacher,
            func.count(Application.id).label("apps_total"),
            func.max(Application.applied_at).label("last_applied"),
        )
        .join(Application, Application.teacher_id == Teacher.id)
        .group_by(Teacher.id)
        .order_by(func.max(Application.applied_at).desc())
    )
    query = tenant_scoped(query, payload, Application.tenant_id)
    if page_size > 0:
        query = query.limit(page_size).offset((page - 1) * page_size)
    rows = (await db.execute(query)).all()

    row_ids = [teacher.id for teacher, _, _ in rows]
    blacklisted_ids = set()
    if rows:
        if payload.role == "super_admin":
            # 超管视角：全量黑名单
            bl_rows = (await db.execute(select(TenantTeacherBlacklist.teacher_id))).all()
        else:
            bl_rows = (await db.execute(
                select(TenantTeacherBlacklist.teacher_id)
                .where(
                    TenantTeacherBlacklist.tenant_id == payload.tenant_id,
                    TenantTeacherBlacklist.teacher_id.in_(row_ids or [0]),
                )
            )).all()
        blacklisted_ids = {r[0] for r in bl_rows}

    # 批量信用聚合，避免逐人三次查询的 N+1（列表页与 CSV 导出共用此路径）
    credit_map = await teacher_credit_map(db, row_ids)

    items = []
    for teacher, apps_total, last_applied in rows:
        credit = credit_map.get(teacher.id, {})
        items.append(MyTeacherItem(
            teacher_id=teacher.id,
            name=teacher.name,
            phone=teacher.phone,
            school=teacher.school,
            gender=teacher.gender,
            applications_total=int(apps_total),
            last_applied_at=last_applied,
            is_blacklisted=teacher.id in blacklisted_ids,
            verify_status=teacher.verify_status,
            verify_reject_reason=teacher.verify_reject_reason,
            verified_at=teacher.verified_at,
            completed_count=credit.get("completed_count", 0),
            violation_count=credit.get("violation_count", 0),
            avg_rating=credit.get("avg_rating"),
        ))
    return items


@router.get("/my-teachers/export")
async def export_my_teachers(
    payload=Depends(require_role("tenant_admin", "super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """中介导出自己的教员名单（CSV，UTF-8 BOM）。"""
    import csv
    import io

    from fastapi.responses import StreamingResponse

    items = await _collect_my_teachers(db, payload)

    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer)
    writer.writerow(["姓名", "手机号", "院校", "投递次数", "成交", "违约", "评分", "黑名单", "最近投递"])
    for item in items:
        writer.writerow([
            item.name,
            item.phone,
            item.school or "",
            item.applications_total,
            item.completed_count,
            item.violation_count,
            item.avg_rating if item.avg_rating is not None else "",
            "是" if item.is_blacklisted else "否",
            item.last_applied_at.strftime("%Y-%m-%d %H:%M:%S") if item.last_applied_at else "",
        ])

    filename = f"my-teachers-{datetime.date.today().isoformat()}.csv"
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/blacklist-status", response_model=list[BlacklistStatusItem])
async def my_blacklist_status(
    payload: TokenPayload = Depends(require_role("teacher")),
    db: AsyncSession = Depends(get_db),
):
    """教员查询自己被哪些中介拉黑（用于教员端可见性提示）。"""
    result = await db.execute(
        select(TenantTeacherBlacklist, Tenant.tenant_name)
        .join(Tenant, Tenant.id == TenantTeacherBlacklist.tenant_id)
        .where(TenantTeacherBlacklist.teacher_id == payload.teacher_id)
        .order_by(TenantTeacherBlacklist.created_at.desc())
    )
    return [
        {
            "tenant_id": bl.tenant_id,
            "tenant_name": tenant_name,
            "reason": bl.reason,
            "created_at": bl.created_at,
        }
        for bl, tenant_name in result.all()
    ]


@router.post("/teachers/{teacher_id}/blacklist", response_model=BlacklistItem)
async def blacklist_teacher(
    teacher_id: int,
    body: BlacklistCreateRequest,
    # 仅中介可操作：黑名单挂在 tenant_id 上（非空约束），超管无租户写入会 500；
    # 老板的全局封禁走教员停用，不经此接口
    payload=Depends(require_role("tenant_admin")),
    db: AsyncSession = Depends(get_db),
):
    """
    中介拉黑教员：仅限制本租户（投递被拒、推荐屏蔽），
    并自动拒绝该教员在本租户所有待审核投递。全局封禁仍是老板权限。
    """
    teacher = await db.get(Teacher, teacher_id)
    if not teacher:
        raise HTTPException(status_code=404, detail="教员不存在")

    tenant_id = payload.tenant_id
    result = await db.execute(
        select(TenantTeacherBlacklist).where(
            TenantTeacherBlacklist.tenant_id == tenant_id,
            TenantTeacherBlacklist.teacher_id == teacher_id,
        )
    )
    record = result.scalar_one_or_none()
    if record:
        raise HTTPException(status_code=409, detail="该教员已在黑名单中")
    db.add(TenantTeacherBlacklist(
        tenant_id=tenant_id,
        teacher_id=teacher_id,
        reason=(body.reason or "")[:255] or None,
    ))
    try:
        await db.flush()
    except IntegrityError as e:
        # uk_tenant_teacher_black 兜底：查重与插入之间并发拉黑同一教员时转 409 而非 500
        raise HTTPException(status_code=409, detail="该教员已在黑名单中") from e

    # 拉黑即清场：拒绝本租户所有 pending 投递，防止黑名单教员继续占用候选位。
    # 条件更新 + rowcount 判定后再通知：stale 快照 ORM 覆写会把并发 shortlist 刚设置的
    # shortlisted 打回 rejected（状态被跨请求覆写）。
    pending_rows = (await db.execute(
        select(Application.id, Application.order_id).where(
            Application.teacher_id == teacher_id,
            Application.tenant_id == tenant_id,
            Application.status == ApplicationStatus.pending,
        )
    )).all()
    now = utcnow()
    for app_id, order_id in pending_rows:
        row = await db.execute(
            update(Application)
            .where(
                Application.id == app_id,
                Application.status == ApplicationStatus.pending,
            )
            .values(status=ApplicationStatus.rejected, rejected_at=now)
        )
        if rowcount(row) == 1:
            db.add(Notification(
                teacher_id=teacher_id,
                title="投递未通过",
                content="您在该中介的投递已被关闭，如需沟通请联系中介。",
                application_id=app_id,
                order_id=order_id,
            ))

    await db.flush()
    return BlacklistItem(
        teacher_id=teacher_id,
        name=teacher.name,
        phone=teacher.phone,
        reason=(body.reason or "")[:255] or None,
        created_at=now,
    )


@router.delete("/teachers/{teacher_id}/blacklist", response_model=OkResponse)
async def unblacklist_teacher(
    teacher_id: int,
    tenant_id: int | None = Query(default=None, gt=0),
    payload=Depends(require_role("tenant_admin", "super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """移出黑名单，恢复该教员在本租户的投递与推荐资格。

    中介仅能操作本租户；老板无归属租户，需显式指定 tenant_id 定位目标中介
    （修复 P2-10：此前超管路径 `tenant_id == None` 恒查空、永远 404）。
    """
    if payload.role == "super_admin":
        if tenant_id is None:
            raise HTTPException(status_code=422, detail="老板操作需指定 tenant_id 以定位目标中介")
        scoped_tenant_id = tenant_id
    else:
        scoped_tenant_id = payload.tenant_id

    result = await db.execute(
        select(TenantTeacherBlacklist).where(
            TenantTeacherBlacklist.tenant_id == scoped_tenant_id,
            TenantTeacherBlacklist.teacher_id == teacher_id,
        )
    )
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="该教员不在黑名单中")
    await db.delete(record)
    await db.flush()
    return {"ok": True}


@router.get("/teachers", response_model=list[TeacherAdminItem])
async def list_teachers(
    q: str | None = None,
    banned: bool | None = None,
    page: int = 1,
    page_size: int = 20,
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """老板端：教员管理列表，支持姓名/手机号关键字与封禁状态筛选。"""
    page = max(1, page)
    page_size = min(max(1, page_size), 100)

    query = select(Teacher).order_by(Teacher.created_at.desc())
    if q and q.strip():
        keyword = q.strip()
        # autoescape：关键字中的 %/_ 按字面匹配，防止全表 LIKE 扫描（P2-7）
        query = query.where(
            (Teacher.name.contains(keyword, autoescape=True))
            | (Teacher.phone.contains(keyword, autoescape=True))
        )
    if banned is not None:
        query = query.where(Teacher.is_banned == banned)

    result = await db.execute(query.offset((page - 1) * page_size).limit(page_size))
    return result.scalars().all()


@router.patch("/teachers/{teacher_id}/ban", response_model=TeacherAdminItem)
async def set_teacher_banned(
    teacher_id: int,
    body: TeacherBanRequest,
    _payload=Depends(require_role("super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """老板端：封禁/解封教员。封禁后不可投递、不可被推荐，存量 token 立即失效。"""
    teacher = await db.get(Teacher, teacher_id)
    if not teacher:
        raise HTTPException(status_code=404, detail="教员不存在")
    teacher.is_banned = body.is_banned
    if body.is_banned:
        # 复用改密的 token 失效机制：封禁前签发的 token 一并作废，
        # 防止被封教员在 72h token 有效期内继续解锁家长联系方式
        teacher.token_valid_after = utcnow()
    await db.flush()
    return teacher


@router.get("/teachers/{teacher_id}/verification/materials/{kind}")
async def read_teacher_verification_material(
    teacher_id: int,
    kind: str,
    payload=Depends(require_role("tenant_admin", "super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """中介端：查看与本租户有投递关联的教员认证材料原图
    （身份证人像面 / 学生证或学信网报告 / 手持照）。鉴权不暴露静态路径。"""
    if kind not in {"id_card", "student_cert", "handheld"}:
        raise HTTPException(status_code=404, detail="材料不存在")
    teacher = await db.get(Teacher, teacher_id)
    if not teacher:
        raise HTTPException(status_code=404, detail="教员不存在")
    if payload.role != "super_admin":
        linked = await db.scalar(
            select(Application.id).where(
                Application.teacher_id == teacher_id,
                Application.tenant_id == payload.tenant_id,
            )
        )
        if not linked:
            raise HTTPException(status_code=404, detail="教员不存在")
    path = {
        "id_card": teacher.id_card_path,
        "student_cert": teacher.student_cert_path,
        "handheld": teacher.handheld_path,
    }[kind]
    if not path:
        raise HTTPException(status_code=404, detail="该材料尚未上传")
    target = verify_file(path)
    media_type = (
        "image/png"
        if target.suffix == ".png"
        else "image/webp"
        if target.suffix == ".webp"
        else "image/jpeg"
    )
    return FileResponse(target, media_type=media_type)


@router.patch("/teachers/{teacher_id}/verification", response_model=TeacherAdminItem)
async def review_teacher_verification(
    teacher_id: int,
    body: TeacherVerificationReviewRequest,
    payload=Depends(require_role("tenant_admin", "super_admin")),
    db: AsyncSession = Depends(get_db),
):
    """中介端：人工审核教员认证材料（公安备案合规：未经核验的学校/学历不得采信与展示）。
    权限=本租户（教员须与本租户有投递关联）或超管旁路。

    approve → verify_status=approved + verified_at，教员解锁投递、对外展示认证标识；
    reject → verify_status=rejected + 驳回原因，教员可修改材料后重新提交。"""
    teacher = await db.get(Teacher, teacher_id)
    if not teacher:
        raise HTTPException(status_code=404, detail="教员不存在")
    if payload.role != "super_admin":
        linked = await db.scalar(
            select(Application.id).where(
                Application.teacher_id == teacher_id,
                Application.tenant_id == payload.tenant_id,
            )
        )
        if not linked:
            raise HTTPException(status_code=404, detail="教员不存在")
    if not teacher.id_card_path or not teacher.student_cert_path:
        raise HTTPException(status_code=409, detail="该教员尚未提交完整认证材料，无法审核")

    if body.action == "approve":
        teacher.verify_status = "approved"
        teacher.verify_reject_reason = None
        teacher.verified_at = utcnow()
    else:
        if not (body.reason or "").strip():
            raise HTTPException(status_code=422, detail="驳回必须填写原因，供教员修改材料")
        teacher.verify_status = "rejected"
        teacher.verify_reject_reason = body.reason.strip()[:200]
    await db.flush()
    return teacher
