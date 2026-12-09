"""
订单路由：B 端批量解析/导入 + 状态流转 + 地址解锁。
"""

import csv
import datetime
import io
import logging
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import Numeric, and_, func, or_, select, update
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database import get_db
from middleware.auth import (
    TokenPayload,
    assert_tenant_scope,
    get_current_user,
    require_role,
    require_tenant_owner,
)
from middleware.rate_limit import check_parse_rate_limit
from models.domain import (
    Application,
    ApplicationStatus,
    FinancialRecord,
    FinancialType,
    Notification,
    Order,
    OrderStatus,
    Tenant,
)
from models.schemas import (
    AddressUnlockResponse,
    BatchArchiveByCodesRequest,
    BatchArchiveByCodesResponse,
    BatchCompleteByCodesRequest,
    BatchCompleteByCodesResponse,
    BatchImportRequest,
    BatchImportResponse,
    BatchParseRequest,
    BatchParseResponse,
    BatchStatusUpdateRequest,
    BatchStatusUpdateResponse,
    OfflineDealRequest,
    OfflineDealResponse,
    OrderDetailResponse,
    OrderImportItem,
    OrderListResponse,
    OrderUpdateRequest,
    ParsedOrderItem,
    TransitRequest,
    TransitResponse,
)
from services import order_semantic, serializers, subscription_push
from services.audit import (
    ACTION_OFFLINE_COMPLETE,
    ACTION_OFFLINE_DEAL,
    ACTION_UNLOCK,
    record_audit,
)
from services.calculator import calculate_info_fee
from services.geo import batch_sync_to_redis, remove_from_redis
from services.order_maintenance import (
    get_redis_client,
    invalidate_board_cache,
    refresh_order_expiry,
)
from services.parser import parse_wechat_batch
from services.pii_crypto import decrypt_pii, encrypt_pii
from utils.clock import utcnow
from utils.db import rowcount
from utils.state_machine import validate_transition

router = APIRouter(prefix="/api/v1/orders", tags=["订单"])

logger = logging.getLogger(__name__)


def _fee_capacity() -> Decimal:
    """精算金额列容量上限：DECIMAL(p,s) → 10^(p-s) − 0.01，随模型加宽自动跟随（F15）。"""
    col_type = Order.__table__.c.calculated_info_fee.type
    # TypeEngine 上不保证有 precision/scale（mypy 拦截点），列类型被改走时显式失败而非错算
    if not isinstance(col_type, Numeric) or col_type.precision is None or col_type.scale is None:
        raise RuntimeError("calculated_info_fee 列类型不是 NUMERIC(p,s)，无法推导金额容量上限")
    return Decimal(10) ** (col_type.precision - col_type.scale) - Decimal("0.01")


def _ensure_fee_capacity(fee: dict) -> None:
    """精算结果落库前校验列容量，超限转 422（F15）。

    防御未来倍率/费率调整后重新溢出；当前费率与 schema 极值
    （base_price ≤999999.99 × 频次 ≤14 × 倍率 ≤1.5 = 20,999,999.79）
    在 DECIMAL(10,2) 上限 99,999,999.99 内不会触发。"""
    cap = _fee_capacity()
    for key in ("total_info_fee", "deposit", "balance"):
        if Decimal(str(fee[key])) > cap:
            raise HTTPException(
                status_code=422,
                detail=f"精算金额 ¥{fee[key]} 超出系统金额容量上限 ¥{cap}，请核对课酬与频次",
            )


def _build_order_detail(
    order: Order,
    include_sensitive: bool = True,
    contact_wechat: str | None = None,
) -> OrderDetailResponse:
    """字段映射单点在 services/serializers.py，此处仅做 schema 包装。"""
    return OrderDetailResponse.model_validate(
        serializers.order_detail_payload(
            order, include_sensitive=include_sensitive, contact_wechat=contact_wechat
        )
    )


async def _get_managed_order(
    order_id: int,
    payload: TokenPayload,
    db: AsyncSession,
) -> Order:
    # 写路径一律锁行：与投递侧资金操作互斥，避免守卫检查与状态写入之间被并发穿透
    result = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    assert_tenant_scope(payload, order.tenant_id, detail="订单不存在")
    return order


def _refresh_order_expiry(order: Order, now: datetime.datetime) -> None:
    """重开招聘统一的有效期策略：从现在起重新计时（含周期标记，见 order_maintenance）。"""
    refresh_order_expiry(order, now)


async def _sync_order_geo(order: Order) -> None:
    try:
        redis = await get_redis_client()
        if order.status == OrderStatus.recruiting:
            await batch_sync_to_redis([order], redis)
        else:
            await remove_from_redis(order.tenant_id, order.id, redis)
    except Exception:
        pass  # Redis 不可用时降级；客户端为单例，连接由池管理
    finally:
        # 订单字段/状态变更影响橱窗 30s 缓存（update/archive/republish/batch-status 共用此钩子）
        await invalidate_board_cache(order.tenant_id)


_PAID_TRIAL_APPLICATION_STATUSES = (
    ApplicationStatus.deposit_paid,
    ApplicationStatus.trial_in_progress,
    ApplicationStatus.balance_paid,
)


async def _ensure_reopenable(db: AsyncSession, order_ids: list[int]) -> None:
    """
    重新开放订单前的资金守卫：存在已收款/试课中投递的订单必须先在投递审核中
    完成退款或没收，禁止直接重置——否则教员已付的钱在台账上凭空消失。
    """
    result = await db.execute(
        select(Application.order_id)
        .where(
            Application.order_id.in_(order_ids),
            Application.status.in_(_PAID_TRIAL_APPLICATION_STATUSES),
        )
        .group_by(Application.order_id)
    )
    if result.first() is not None:
        raise HTTPException(
            status_code=409,
            detail="订单仍有已收定金/试课中的投递，请先在投递审核中完成退款或没收，再重新开放",
        )


async def _reset_applications_for_republish(
    db: AsyncSession,
    order: Order,
) -> None:
    """
    重开订单时清理未产生资金往来的活跃投递并通知教员；已收款的投递由 _ensure_reopenable 先拦截。
    逐条条件更新（WHERE status IN pending/shortlisted）+ rowcount 判定后再通知：
    stale 快照直接 ORM 覆写会把并发 shortlist 刚设置的 shortlisted 打回 rejected（状态被跨请求覆写）。
    调用方已持有订单行锁，MySQL 下本函数与资金端点串行。
    """
    result = await db.execute(
        select(Application.id, Application.teacher_id).where(
            Application.order_id == order.id,
            Application.status.in_((ApplicationStatus.pending, ApplicationStatus.shortlisted)),
        )
    )
    candidates = result.all()
    now = utcnow()
    content = f"您投递的「{order.grade_subject}」订单已重新开放，原投递自动关闭。"
    for application_id, teacher_id in candidates:
        row = await db.execute(
            update(Application)
            .where(
                Application.id == application_id,
                Application.status.in_((ApplicationStatus.pending, ApplicationStatus.shortlisted)),
            )
            .values(status=ApplicationStatus.rejected, rejected_at=now)
        )
        if rowcount(row) == 1:
            db.add(
                Notification(
                    teacher_id=teacher_id,
                    title="订单重新发布",
                    content=content[:255],
                    application_id=application_id,
                    order_id=order.id,
                )
            )

    result = await db.execute(
        select(Application).where(
            Application.order_id == order.id,
            Application.status == ApplicationStatus.refunded,
            Application.rejected_at.is_(None),
        )
    )
    for application in result.scalars().all():
        application.rejected_at = now


# ── B 端接口 ──


@router.post("/batch-parse", response_model=BatchParseResponse)
async def batch_parse(
    body: BatchParseRequest,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """
    接收微信文本 → DeepSeek 解析 → 高德编码 → 精算 → 返回预览。
    B 端中介专属。带每租户频率限制，防止刷爆 AI 账单。
    地理编码以租户所在城市锚定：无城市前缀的地址不会解析到外地同名地名，
    编码结果偏离租户城市过远的订单整单拒绝（由 parse 层给出警告）。
    """
    await check_parse_rate_limit(payload)

    city_hint: str | None = None
    if payload.tenant_id is not None:
        tenant = await db.get(Tenant, payload.tenant_id)
        city_hint = tenant.city if tenant else None

    try:
        items, parse_warnings = await parse_wechat_batch(body.raw_text, city_hint=city_hint)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        # 内部异常细节只进服务端日志，不回传客户端
        logger.exception("batch parse failed for tenant %s", payload.tenant_id)
        raise HTTPException(
            status_code=500,
            detail="AI 解析服务暂时不可用，请稍后重试；若持续失败请联系平台。",
        ) from e
    return BatchParseResponse(
        items=[ParsedOrderItem.model_validate(item) for item in items],
        count=len(items),
        warnings=parse_warnings,
    )


@router.post("/batch-import", response_model=BatchImportResponse)
async def batch_import(
    body: BatchImportRequest,
    background_tasks: BackgroundTasks,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """
    前端勾选确认的订单数组 → 批量入库 → 同步 Redis GEO。
    B 端中介专属。
    """
    if payload.tenant_id is None:
        raise HTTPException(status_code=403, detail="未关联中介，无法导入订单")

    now = utcnow()
    expire_at = now + datetime.timedelta(hours=settings.ORDER_EXPIRE_HOURS)

    raw_ids = [item.raw_id for item in body.items]
    existing_result = await db.execute(
        select(Order).where(
            Order.tenant_id == payload.tenant_id,
            Order.raw_id.in_(raw_ids),
        )
    )
    existing_map = {o.raw_id: o for o in existing_result.scalars().all()}
    skipped_duplicates: set[str] = set()
    awakened_ids: list[str] = []
    awakened_orders: list[Order] = []
    seen_in_batch: set[str] = set()

    def price_fields(item: OrderImportItem) -> tuple[float, float, float]:
        """标准价订单一律由服务端按费率重算，不信任客户端金额；
        自带价（base_price<=0）金额置零，投递时按教员报价精算。"""
        if item.base_price > 0:
            try:
                fee = calculate_info_fee(
                    base_price=item.base_price,
                    weekly_frequency=item.weekly_frequency,
                    is_summer_vacation=item.is_summer_vacation,
                )
            except ValueError as e:
                raise HTTPException(status_code=422, detail=f"订单 {item.raw_id}: {e}") from e
            _ensure_fee_capacity(fee)
            return fee["total_info_fee"], fee["deposit"], fee["balance"]
        return 0.0, 0.0, 0.0

    def apply_wake(order: Order, item: OrderImportItem) -> None:
        """重录唤醒：同编号订单刷新内容、续期并打周期标记。
        已归档单复活为招聘中；已完成单不动（成交历史不可被重录改写）。"""
        info_fee, deposit_amount, balance_amount = price_fields(item)
        order.raw_text = item.raw_text
        order.grade_subject = item.grade_subject
        order.requirements = item.requirements
        order.price_total = item.price_total
        # Decimal/Numeric 列显式收窄：float 直赋会被 mypy 拒绝，str 中转避免二进制浮点尾差
        order.base_price = Decimal(str(item.base_price))
        order.weekly_frequency = item.weekly_frequency
        order.is_summer_vacation = item.is_summer_vacation
        order.exact_address = encrypt_pii(item.exact_address)
        order.parent_phone = encrypt_pii(item.parent_phone)
        order.fuzzy_address = item.fuzzy_address
        order.subway_remark = item.subway_remark
        order.lng = Decimal(str(item.lng))
        order.lat = Decimal(str(item.lat))
        order.calculated_info_fee = Decimal(str(info_fee))
        order.deposit_amount = Decimal(str(deposit_amount))
        order.balance_amount = Decimal(str(balance_amount))
        order.status = OrderStatus.recruiting
        order.expired_at = expire_at
        order.expiry_refreshed_at = now

    orders = []
    for item in body.items:
        if item.raw_id in seen_in_batch:
            skipped_duplicates.add(item.raw_id)
            continue
        existing = existing_map.get(item.raw_id)
        if existing is not None:
            if existing.status == OrderStatus.completed:
                # 已成交单的编号被复用（群里旧单重发）：如实跳过，不改写历史
                skipped_duplicates.add(item.raw_id)
                continue
            seen_in_batch.add(item.raw_id)
            apply_wake(existing, item)
            awakened_ids.append(item.raw_id)
            awakened_orders.append(existing)
            continue
        seen_in_batch.add(item.raw_id)

        info_fee, deposit_amount, balance_amount = price_fields(item)
        order = Order(
            tenant_id=payload.tenant_id,
            raw_id=item.raw_id,
            raw_text=item.raw_text,
            grade_subject=item.grade_subject,
            requirements=item.requirements,
            price_total=item.price_total,
            base_price=item.base_price,
            weekly_frequency=item.weekly_frequency,
            is_summer_vacation=item.is_summer_vacation,
            exact_address=encrypt_pii(item.exact_address),
            parent_phone=encrypt_pii(item.parent_phone),
            fuzzy_address=item.fuzzy_address,
            subway_remark=item.subway_remark,
            lng=item.lng,
            lat=item.lat,
            calculated_info_fee=info_fee,
            deposit_amount=deposit_amount,
            balance_amount=balance_amount,
            status=OrderStatus.recruiting,
            expired_at=expire_at,
        )
        db.add(order)
        orders.append(order)

    if not orders and not awakened_orders:
        return BatchImportResponse(
            imported=0,
            skipped_duplicates=sorted(skipped_duplicates),
            awakened=sorted(awakened_ids),
        )

    try:
        await db.flush()  # 获取 ID
    except IntegrityError as e:
        raise HTTPException(status_code=409, detail="存在重复订单编号，请刷新订单列表后重试") from e
    except DataError as e:
        # MySQL 严格模式超长数据（PII 密文超列宽的畸形输入）在 flush 才暴露：转 422 让 B 端修正，不吞成 500
        raise HTTPException(
            status_code=422,
            detail="存在超长字段（家长联系电话或门牌地址），请检查后重试",
        ) from e

    # 先提交再同步 Redis：commit 失败回滚时不会在地图上留下幽灵订单（P2-9）
    await db.commit()

    # 异步写入 Redis GEO（新单 + 被唤醒单的坐标/有效期都要刷新）
    try:
        redis = await get_redis_client()
        await batch_sync_to_redis([*orders, *awakened_orders], redis)
    except Exception:
        pass  # Redis 不可用时降级，MySQL 仍可正常工作
    finally:
        await invalidate_board_cache(payload.tenant_id)

    # 响应返回后异步收尾：语义索引同步 + 订阅匹配推送（独立会话；失败由调度兜底）
    background_tasks.add_task(
        order_semantic.sync_order_ids, [o.id for o in (*orders, *awakened_orders)]
    )
    background_tasks.add_task(
        subscription_push.deliver_for_orders, [o.id for o in (*orders, *awakened_orders)]
    )

    return BatchImportResponse(
        imported=len(orders),
        skipped_duplicates=sorted(skipped_duplicates),
        awakened=sorted(awakened_ids),
    )


# ── 状态流转（B 端 + C 端） ──


@router.post("/{order_id}/transit", response_model=TransitResponse)
async def transit_status(
    order_id: int,
    body: TransitRequest,
    payload: TokenPayload = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """订单状态流转。角色不同可触发的目标状态不同。"""
    # 重开会触发资金守卫检查，先锁行与投递侧资金操作互斥
    result = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")

    # 租户隔离：非超管只能操作自己租户的订单
    assert_tenant_scope(payload, order.tenant_id, detail="订单不存在")

    previous_status = _current_status(order)

    try:
        validate_transition(previous_status, body.target_status, payload.role)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    order.status = body.target_status

    # 状态流转时的副操作
    if body.target_status == OrderStatus.recruiting:
        # 重新开放招聘：存在已收款投递的订单必须先完成资金处置
        await _ensure_reopenable(db, [order_id])
        await _reset_applications_for_republish(db, order)
        order.selected_teacher_id = None
        _refresh_order_expiry(order, utcnow())
    if body.target_status == OrderStatus.archived:
        try:
            redis = await get_redis_client()
            await remove_from_redis(order.tenant_id, order.id, redis)
        except Exception:
            pass

    # 先提交再做 Redis 收尾：回滚时不会误写/误删缓存（P2-9）
    await db.commit()
    await invalidate_board_cache(order.tenant_id)
    return TransitResponse(
        order_id=order_id,
        previous_status=previous_status,
        current_status=body.target_status,
    )


# ── C 端 / B 端：地址解锁（卡点接口） ──


@router.get("/{order_id}/address-unlock", response_model=AddressUnlockResponse)
async def address_unlock(
    order_id: int,
    request: Request,
    payload: TokenPayload = Depends(require_role("teacher")),
    db: AsyncSession = Depends(get_db),
):
    """
    获取家长真实地址与电话。
    仅正在试课或已补齐尾款的教员可解锁。
    """
    result = await db.execute(
        select(Application).where(
            Application.order_id == order_id,
            Application.teacher_id == payload.teacher_id,
        )
    )
    application = result.scalar_one_or_none()

    if not application or application.status not in (
        ApplicationStatus.trial_in_progress,
        ApplicationStatus.balance_paid,
    ):
        raise HTTPException(
            status_code=403,
            detail="当前还未轮到你试课，暂不能查看家长真实电话与门牌号。",
        )

    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")

    # PII 出口必须可追溯：谁、何时、从哪个 IP 解锁了哪单的家长联系方式
    await record_audit(
        db,
        actor_role=payload.role,
        actor_id=payload.teacher_id or 0,
        action=ACTION_UNLOCK,
        object_id=order_id,
        tenant_id=order.tenant_id,
        object_type="order",
        request=request,
    )

    return AddressUnlockResponse(
        exact_address=decrypt_pii(order.exact_address),
        parent_phone=decrypt_pii(order.parent_phone),
    )


@router.get("/export")
async def export_orders(
    status: str | None = None,
    q: str | None = None,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端导出本租户订单列表（CSV，UTF-8 BOM），支持状态与编号筛选。
    按 id 倒序 keyset 分批查询、逐批产出：大租户导出不再一次性物化全量实体
    （同步拼 CSV 卡事件循环 + 数百 MB 内存峰值），行序仍为最新在前。"""
    if payload.tenant_id is None:
        raise HTTPException(status_code=403, detail="未关联中介，无法导出")

    query = select(Order).where(Order.tenant_id == payload.tenant_id)
    status_condition = _order_status_filter(status)
    if status_condition is not None:
        query = query.where(status_condition)
    if q and q.strip():
        query = query.where(Order.raw_id.contains(q.strip(), autoescape=True))

    status_labels = {
        OrderStatus.recruiting: "招聘中",
        OrderStatus.trial_in_progress: "试课中",
        OrderStatus.completed: "已完成",
        OrderStatus.archived: "已归档",
    }

    def _order_rows(orders) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for o in orders:
            writer.writerow(
                [
                    o.raw_id,
                    o.grade_subject,
                    o.price_total,
                    f"{float(o.base_price):.2f}",
                    o.weekly_frequency,
                    "是" if o.is_summer_vacation else "否",
                    f"{float(o.calculated_info_fee):.2f}",
                    f"{float(o.deposit_amount):.2f}",
                    f"{float(o.balance_amount):.2f}",
                    o.fuzzy_address,
                    status_labels.get(o.status, o.status.value),
                    o.created_at.strftime("%Y-%m-%d %H:%M:%S") if o.created_at else "",
                    o.expired_at.strftime("%Y-%m-%d %H:%M:%S") if o.expired_at else "",
                ]
            )
        return buffer.getvalue()

    filename = f"orders-{datetime.date.today().isoformat()}.csv"

    async def row_stream():
        # 注意：生成器内继续使用 get_db 注入的 session 依赖 FastAPI ≥0.106 把依赖
        # 退出栈延后到响应发送完成的语义（当前 pin fastapi==0.141.1 可用）；
        # 降级 FastAPI 会让流中报 session closed。流中异常发生在响应头之后，
        # 客户端只会拿到无报错的截断文件，改动此结构前先确认导出侧的容错。
        header_buf = io.StringIO()
        header_buf.write("\ufeff")
        csv.writer(header_buf).writerow(
            [
                "订单编号",
                "年级科目",
                "课酬文本",
                "单次课酬",
                "每周次数",
                "寒暑假",
                "信息费",
                "定金",
                "尾款",
                "展示地址",
                "状态",
                "创建时间",
                "过期时间",
            ]
        )
        yield header_buf.getvalue()

        last_id: int | None = None
        while True:
            batch_query = query.order_by(Order.id.desc()).limit(500)
            if last_id is not None:
                batch_query = batch_query.where(Order.id < last_id)
            orders = (await db.execute(batch_query)).scalars().all()
            if not orders:
                break
            last_id = orders[-1].id
            yield _order_rows(orders)
            if len(orders) < 500:
                break

    return StreamingResponse(
        row_stream(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── 查询接口 ──


def _order_status_filter(status: str | None):
    """status 查询参数 → SQL 条件。

    除真实订单状态外，支持「待完善」伪状态（incomplete）：招聘中且
    （待定价 base_price<=0 或 无有效坐标 lng/lat=0）——两者都让订单在
    橱窗/地图/匹配里残缺，静默积压不如显式队列催办。未知状态 422 拒绝。
    """
    if not status:
        return None
    if status == "incomplete":
        return and_(
            Order.status == OrderStatus.recruiting,
            or_(Order.base_price <= 0, and_(Order.lng == 0.0, Order.lat == 0.0)),
        )
    try:
        order_status = OrderStatus(status)
    except ValueError:
        raise HTTPException(status_code=422, detail="未知的状态筛选") from None
    return Order.status == order_status


def _current_status(order: Order) -> OrderStatus:
    """DB 层可空的 status 按业务不变量收窄：所有写入路径恒置默认值，
    NULL 仅可能来自遗留数据，流转前显式拒绝而非静默按未知态处理。"""
    if order.status is None:
        raise HTTPException(status_code=409, detail="订单状态异常，请联系平台排查")
    return order.status


@router.post("/batch-status", response_model=BatchStatusUpdateResponse)
async def batch_update_status(
    body: BatchStatusUpdateRequest,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：批量整理订单状态，用于运营侧快速收纳列表。"""
    if payload.tenant_id is None:
        raise HTTPException(status_code=403, detail="未关联中介，无法操作订单")
    if body.target_status not in (
        OrderStatus.recruiting,
        OrderStatus.archived,
    ):
        raise HTTPException(
            status_code=422,
            detail="批量状态仅支持招聘中、已归档；成交必须走投递审核流程确认",
        )

    # 按 id 升序加锁：与单订单锁路径（transit/资金端点）交叉时锁定顺序确定，
    # 避免 IN(...) 批量锁与单行锁乱序互相等待产生 InnoDB 死锁
    ordered_ids = sorted(set(body.order_ids))
    result = await db.execute(
        select(Order)
        .where(
            Order.tenant_id == payload.tenant_id,
            Order.id.in_(ordered_ids),
        )
        .with_for_update()
        .order_by(Order.id)
    )
    orders = result.scalars().all()

    for order in orders:
        try:
            validate_transition(_current_status(order), body.target_status, payload.role)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"订单 {order.raw_id}: {e}") from e
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e

    now = utcnow()
    transition_ids = [o.id for o in orders if o.status != body.target_status]
    if body.target_status == OrderStatus.recruiting and transition_ids:
        # 批量重开同样必须先完成已收款投递的资金处置
        await _ensure_reopenable(db, transition_ids)

    updated = 0
    for order in orders:
        if order.status == body.target_status:
            continue
        order.status = body.target_status
        if body.target_status == OrderStatus.recruiting:
            # 与 transit/republish 同口径：重开时清理未产生资金往来的活跃投递
            await _reset_applications_for_republish(db, order)
            _refresh_order_expiry(order, now)
            order.selected_teacher_id = None
        updated += 1

    await db.flush()
    # 先提交再同步 Redis：commit 失败回滚时不会在地图上留下幽灵订单（P2-9）
    await db.commit()

    # 按目标状态聚合一次 Redis 同步 + 单次看板缓存失效，替代逐单 N 次往返（P2-3）
    try:
        redis = await get_redis_client()
        recruiting_orders = [o for o in orders if o.status == OrderStatus.recruiting]
        if recruiting_orders:
            await batch_sync_to_redis(recruiting_orders, redis)
        for order in orders:
            if order.status != OrderStatus.recruiting:
                await remove_from_redis(order.tenant_id, order.id, redis)
    except Exception:
        pass  # Redis 不可用时降级，MySQL 仍可正常工作
    finally:
        await invalidate_board_cache(payload.tenant_id)

    return BatchStatusUpdateResponse(
        updated=updated,
        skipped=max(0, len(body.order_ids) - updated),
    )


@router.post("/batch-archive-by-codes", response_model=BatchArchiveByCodesResponse)
async def batch_archive_by_codes(
    body: BatchArchiveByCodesRequest,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：按编号清单批量归档（中介线下整理好编号后粘贴，一键从橱窗下架）。

    编号支持 raw_id 与数字 id 混合；对上但状态非招聘中的单（已完成/已归档）
    计入 skipped——本就不在橱窗；对不上的编号原样返回 not_found 供核对。
    归档动作本身完全复用 batch-status 主体（租户隔离/行锁/状态机/缓存失效）。"""
    if payload.tenant_id is None:
        raise HTTPException(status_code=403, detail="未关联中介，无法操作订单")

    # 归一化：去空白、去重、保序（分隔符兼容逗号/中文逗号/分号/换行/空格）
    codes: list[str] = []
    seen: set[str] = set()
    for raw in body.codes:
        for token in (
            raw.replace("，", ",")
            .replace("；", ";")
            .replace(";", ",")
            .replace("\n", ",")
            .split(",")
        ):
            code = token.strip()
            if code and code.upper() not in seen:
                seen.add(code.upper())
                codes.append(code)
    if not codes:
        raise HTTPException(status_code=422, detail="未解析到有效编号")

    # 租户内匹配编号：数字项同时尝试 id 精确匹配，非数字项按 raw_id 大小写不敏感匹配
    raw_codes = [c for c in codes if not c.isdigit()]
    id_candidates = {int(c) for c in codes if c.isdigit() and len(c) <= 10}
    match_filters = [Order.tenant_id == payload.tenant_id]
    if raw_codes:
        match_filters.append(func.upper(Order.raw_id).in_([c.upper() for c in raw_codes]))
    if id_candidates:
        match_filters.append(Order.id.in_(id_candidates))
    matched = (
        await db.scalars(select(Order).where(or_(*match_filters[1:]), match_filters[0]))
    ).all()

    matched_upper = {o.raw_id.upper(): o for o in matched if o.raw_id is not None}
    to_archive_ids: list[int] = []
    skipped = 0
    matched_code_set: set[str] = set()
    for code in codes:
        order = matched_upper.get(code.upper())
        if order is None and code.isdigit():
            order = next((o for o in matched if o.id == int(code)), None)
        if order is None:
            continue
        matched_code_set.add(code.upper())
        if order.status == OrderStatus.recruiting:
            to_archive_ids.append(order.id)
        else:
            skipped += 1
    not_found = [c for c in codes if c.upper() not in matched_code_set]

    archived = 0
    if to_archive_ids:
        outcome = await batch_update_status(
            BatchStatusUpdateRequest(order_ids=to_archive_ids, target_status=OrderStatus.archived),
            payload=payload,
            db=db,
        )
        archived = outcome.updated

    return BatchArchiveByCodesResponse(archived=archived, skipped=skipped, not_found=not_found)


@router.post("/batch-complete-by-codes", response_model=BatchCompleteByCodesResponse)
async def batch_complete_by_codes(
    body: BatchCompleteByCodesRequest,
    request: Request,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：按编号清单批量线下成交（线下撮合完成、未走平台投递的单入台账）。

    编号归一化/匹配与 batch-archive-by-codes 完全同构。护栏：
    - 仅招聘中的单可直达已完成；已完成/已归档计 skipped；
    - 名下有已收款投递（定金/试课/尾款已动）的单列入 blocked 拒绝——这些必须走
      投递审核流程完成，否则资金记录悬空（2026-11-16 用户拍板开放线下成交通道）。
    成交落库：status=completed + completed_at；教员留空（线下单无平台投递）；
    逐单审计 action=order_offline_complete；出地图 + 失效橱窗缓存。
    本接口是绕过状态机白名单的受控业务通道（recruiting→completed 直达），
    与 batch-status 的"成交必须走投递审核"约束并存，仅编号清单入口放行。
    """
    if payload.tenant_id is None:
        raise HTTPException(status_code=403, detail="未关联中介，无法操作订单")

    # 归一化：去空白、去重、保序（分隔符兼容逗号/中文逗号/分号/换行/空格）
    codes: list[str] = []
    seen: set[str] = set()
    for raw in body.codes:
        for token in (
            raw.replace("，", ",")
            .replace("；", ";")
            .replace(";", ",")
            .replace("\n", ",")
            .split(",")
        ):
            code = token.strip()
            if code and code.upper() not in seen:
                seen.add(code.upper())
                codes.append(code)
    if not codes:
        raise HTTPException(status_code=422, detail="未解析到有效编号")

    raw_codes = [c for c in codes if not c.isdigit()]
    id_candidates = {int(c) for c in codes if c.isdigit() and len(c) <= 10}
    match_filters = [Order.tenant_id == payload.tenant_id]
    if raw_codes:
        match_filters.append(func.upper(Order.raw_id).in_([c.upper() for c in raw_codes]))
    if id_candidates:
        match_filters.append(Order.id.in_(id_candidates))
    matched = (
        await db.scalars(select(Order).where(or_(*match_filters[1:]), match_filters[0]))
    ).all()

    # 已收款投递守卫：一次查出本批订单名下有资金动作的投递，命中即拒绝
    paid_order_ids: set[int] = set()
    if matched:
        paid_app_rows = await db.execute(
            select(Application.order_id).where(
                Application.order_id.in_([o.id for o in matched]),
                Application.status.in_(
                    [
                        ApplicationStatus.deposit_paid,
                        ApplicationStatus.trial_in_progress,
                        ApplicationStatus.balance_paid,
                    ]
                ),
            )
        )
        paid_order_ids = {row[0] for row in paid_app_rows.all()}

    matched_upper = {o.raw_id.upper(): o for o in matched if o.raw_id is not None}
    # 先按编号分类、循环后统一落状态：同单被多编号命中时按单计数（与归档口径一致）
    to_complete_ids: list[int] = []
    completed_orders: list[Order] = []
    skipped = 0
    blocked: list[str] = []
    matched_code_set: set[str] = set()
    for code in codes:
        order = matched_upper.get(code.upper())
        if order is None and code.isdigit():
            order = next((o for o in matched if o.id == int(code)), None)
        if order is None:
            continue
        matched_code_set.add(code.upper())
        if order.status != OrderStatus.recruiting:
            skipped += 1
            continue
        if order.id in paid_order_ids:
            blocked.append(code)
            continue
        if order.id not in to_complete_ids:
            to_complete_ids.append(order.id)

    orders_by_id = {o.id: o for o in matched}
    for oid in to_complete_ids:
        order = orders_by_id[oid]
        order.status = OrderStatus.completed
        completed_orders.append(order)
        await record_audit(
            db,
            actor_role=payload.role,
            actor_id=payload.tenant_id or 0,
            action=ACTION_OFFLINE_COMPLETE,
            object_id=order.id,
            tenant_id=order.tenant_id,
            request=request,
        )

    if completed_orders:
        # 先提交再同步 Redis（P2-9）：成交出地图 + 失效橱窗缓存
        await db.commit()
        try:
            redis = await get_redis_client()
            for order in completed_orders:
                await remove_from_redis(order.tenant_id, order.id, redis)
        except Exception:
            pass  # Redis 不可用时降级，MySQL 仍可正常工作
        await invalidate_board_cache(payload.tenant_id)

    not_found = [c for c in codes if c.upper() not in matched_code_set]
    return BatchCompleteByCodesResponse(
        completed=len(completed_orders), skipped=skipped, not_found=not_found, blocked=blocked
    )


@router.post("/{order_id}/offline-deal", response_model=OfflineDealResponse)
async def record_offline_deal(
    order_id: int,
    body: OfflineDealRequest,
    request: Request,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：线下成交录账——成交同时登记实收信息费，账目有据可查。

    与 batch-complete-by-codes（只改状态、不记账）的区别：本接口写入一条
    `offline_deal_in` 财务流水，金额是中介**实际收到**的钱，系统不推算
    （推算值仅在响应里回显供核对），因此账目与现金一致、可对账。

    护栏：
    - 订单必须属于当前中介；
    - 已有已收款投递（定金/试课/尾款已动）的订单拒绝——那类必须走投递审核完成，
      否则同一笔钱会被记两次（平台流水 + 线下录账）；
    - 已完成订单拒绝重复录账；
    - 金额必须为正。
    记账与状态流转同事务提交；逐单审计 action=order_offline_deal。
    """
    order = (await db.scalars(select(Order).where(Order.id == order_id).with_for_update())).first()
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    if payload.tenant_id is None or order.tenant_id != payload.tenant_id:
        raise HTTPException(status_code=403, detail="无权操作该订单")
    if order.status == OrderStatus.completed:
        raise HTTPException(status_code=409, detail="该单已完成，无需重复录账")
    if order.status not in (OrderStatus.recruiting, OrderStatus.archived):
        raise HTTPException(
            status_code=409,
            detail="该单正在试课流程中，请走投递审核完成，避免资金重复记账",
        )

    has_paid = (
        await db.scalars(
            select(Application.id).where(
                Application.order_id == order.id,
                Application.status.in_(
                    [
                        ApplicationStatus.deposit_paid,
                        ApplicationStatus.trial_in_progress,
                        ApplicationStatus.balance_paid,
                    ]
                ),
            )
        )
    ).first()
    if has_paid is not None:
        raise HTTPException(
            status_code=409,
            detail="该单已有平台收款投递，请走投递审核完成，避免同一笔钱重复入账",
        )

    amount = Decimal(str(body.amount)).quantize(Decimal("0.01"))
    if amount <= 0:
        raise HTTPException(status_code=422, detail="录账金额必须大于 0")

    # 成交日期：补录历史成交时以真实发生日入账，否则流水全堆在录账当天，
    # 「本月/近7天」等期间口径失真。不得晚于当前时间，也不得早于订单发布。
    deal_at = body.deal_at or utcnow()
    if deal_at.tzinfo is not None:
        deal_at = deal_at.astimezone(datetime.UTC).replace(tzinfo=None)
    if deal_at > utcnow():
        raise HTTPException(status_code=422, detail="成交日期不能晚于当前时间")
    order_created = order.created_at
    if order_created is not None:
        if order_created.tzinfo is not None:
            order_created = order_created.astimezone(datetime.UTC).replace(tzinfo=None)
        if deal_at < order_created:
            raise HTTPException(
                status_code=422,
                detail=f"成交日期不能早于订单发布时间（{order_created:%Y-%m-%d}）",
            )

    remark_parts = ["线下成交录账"]
    if body.teacher_name:
        remark_parts.append(f"老师：{body.teacher_name}")
    if body.remark:
        remark_parts.append(body.remark)
    record = FinancialRecord(
        order_id=order.id,
        tenant_id=order.tenant_id,
        teacher_id=None,  # 线下撮合，无平台教员
        amount=amount,
        type=FinancialType.offline_deal_in,
        remark="；".join(remark_parts)[:255],
        operator_role=payload.role,
        created_at=deal_at,
    )
    db.add(record)
    await db.flush()

    order.status = OrderStatus.completed
    order.completed_at = utcnow()
    await record_audit(
        db,
        actor_role=payload.role,
        actor_id=payload.tenant_id or 0,
        action=ACTION_OFFLINE_DEAL,
        object_id=order.id,
        tenant_id=order.tenant_id,
        request=request,
    )
    # 记账 + 状态同事务提交：任一失败都不会留下"已完成但没记账"的单
    await db.commit()

    try:
        redis = await get_redis_client()
        await remove_from_redis(order.tenant_id, order.id, redis)
    except Exception:
        pass  # Redis 不可用时降级，地图索引由下次批量同步兜底
    await invalidate_board_cache(order.tenant_id)

    return OfflineDealResponse(
        order_id=order.id,
        raw_id=order.raw_id,
        amount=float(amount),
        record_id=record.id,
        order_status=order.status.value,
        expected_fee=float(order.calculated_info_fee or 0),
    )


@router.get("/", response_model=OrderListResponse)
async def list_orders(
    status: str | None = None,
    q: str | None = None,
    page: int = 1,
    page_size: int = 20,
    payload: TokenPayload = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """分页查询订单列表。B 端看自己的，C 端看所有 recruiting。
    status 支持「待完善」伪状态（incomplete）：待定价或缺坐标的招聘中订单。"""
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    filters = []

    if payload.role in ("tenant_admin", "super_admin") and payload.tenant_id:
        filters.append(Order.tenant_id == payload.tenant_id)
    elif payload.role == "teacher":
        filters.append(Order.status == OrderStatus.recruiting)

    now = utcnow()
    filters.append((Order.status != OrderStatus.recruiting) | (Order.expired_at > now))

    status_condition = _order_status_filter(status)
    if status_condition is not None:
        filters.append(status_condition)
    elif not q:
        filters.append(Order.status.notin_([OrderStatus.completed, OrderStatus.archived]))

    if q:
        keyword = q.strip()
        if keyword:
            filters.append(Order.raw_id.contains(keyword, autoescape=True))

    query = (
        select(Order)
        .where(*filters)
        .order_by(Order.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    orders = result.scalars().all()

    # count 与数据查询共用过滤条件，直接聚合订单表（全列子查询无法走索引覆盖，P2-2）
    total_result = await db.execute(select(func.count()).select_from(Order).where(*filters))
    total = total_result.scalar() or 0

    is_teacher_view = payload.role not in ("tenant_admin", "super_admin")
    return {
        "items": [
            serializers.order_list_payload(o, is_teacher_view=is_teacher_view) for o in orders
        ],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


@router.get("/{order_id}", response_model=OrderDetailResponse)
async def get_order_detail(
    order_id: int,
    payload: TokenPayload = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """查看订单详情。教员可看招募中的脱敏完整信息，B 端看自己租户订单。"""
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")

    is_teacher = payload.role not in ("tenant_admin", "super_admin")
    if not is_teacher:
        assert_tenant_scope(payload, order.tenant_id, detail="订单不存在")
    elif order.status != OrderStatus.recruiting:
        result = await db.execute(
            select(Application).where(
                Application.order_id == order_id,
                Application.teacher_id == payload.teacher_id,
            )
        )
        if not result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="订单不存在")

    # 教员侧一律脱敏：家长联系方式不进入教员链路，改由"联系对接中介"推进；
    # B 端拥有中介微信数据，无需回传
    contact_wechat = None
    if is_teacher:
        tenant = await db.get(Tenant, order.tenant_id)
        contact_wechat = tenant.contact_wechat if tenant else None
    return _build_order_detail(
        order, include_sensitive=not is_teacher, contact_wechat=contact_wechat
    )


@router.patch("/{order_id}", response_model=OrderDetailResponse)
async def update_order(
    order_id: int,
    body: OrderUpdateRequest,
    background_tasks: BackgroundTasks,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：编辑订单基础信息、价格、地址和有效期。"""
    order = await _get_managed_order(order_id, payload, db)
    if order.status != OrderStatus.recruiting:
        raise HTTPException(
            status_code=409,
            detail="仅招聘中的订单可编辑；试课中/已完成订单的价格与家长信息已被锁定",
        )
    data = body.model_dump(exclude_unset=True)
    # 显式 null 只对可空字段生效（清空备注/联系方式）；写入非空列会 500，这里按未提供处理
    clearable = {"requirements", "exact_address", "parent_phone", "subway_remark"}
    data = {
        field: value for field, value in data.items() if value is not None or field in clearable
    }

    recalculation_fields = {"base_price", "weekly_frequency", "is_summer_vacation"}
    should_recalculate = any(
        field in data and data[field] != getattr(order, field) for field in recalculation_fields
    )

    for field, value in data.items():
        # 家长 PII 两字段落库前加密（ADR-0005）；其余字段原样
        setattr(
            order,
            field,
            encrypt_pii(value) if field in ("exact_address", "parent_phone") else value,
        )

    # 管理端直接改有效期 = 开启新的提醒周期：打标，临期提醒按它去重（OPEN-ISSUES §1.1）
    if "expired_at" in data:
        order.expiry_refreshed_at = utcnow()

    if should_recalculate and float(order.base_price) > 0:
        try:
            fee = calculate_info_fee(
                base_price=float(order.base_price),
                weekly_frequency=order.weekly_frequency or 1,
                is_summer_vacation=bool(order.is_summer_vacation),
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        _ensure_fee_capacity(fee)
        order.calculated_info_fee = fee["total_info_fee"]
        order.deposit_amount = fee["deposit"]
        order.balance_amount = fee["balance"]
    elif should_recalculate:
        # 转自带价（价格改为 0）：清空订单级费率，与导入置零口径一致（P2-14）
        order.calculated_info_fee = Decimal("0.00")
        order.deposit_amount = Decimal("0.00")
        order.balance_amount = Decimal("0.00")

    # 先提交再同步 Redis：回滚时不会留下脏缓存（P2-9）
    try:
        await db.commit()
    except DataError as e:
        # 同 batch-import：超长字段在 MySQL 严格模式落库才暴露，转 422 而非 500
        raise HTTPException(
            status_code=422,
            detail="存在超长字段（家长联系电话或门牌地址），请检查后重试",
        ) from e
    await _sync_order_geo(order)
    # 文本字段可能被编辑：响应返回后异步重嵌语义索引（失败由调度兜底）
    background_tasks.add_task(order_semantic.sync_order_ids, [order.id])
    return _build_order_detail(order)


@router.post("/{order_id}/archive", response_model=OrderDetailResponse)
async def archive_order(
    order_id: int,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：手动下架订单。"""
    order = await _get_managed_order(order_id, payload, db)
    try:
        validate_transition(_current_status(order), OrderStatus.archived, payload.role)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    order.status = OrderStatus.archived
    # 先提交再同步 Redis：回滚时不会误删地图坐标（P2-9）
    await db.commit()
    await _sync_order_geo(order)
    return _build_order_detail(order)


@router.post("/{order_id}/republish", response_model=OrderDetailResponse)
async def republish_order(
    order_id: int,
    payload: TokenPayload = Depends(require_tenant_owner()),
    db: AsyncSession = Depends(get_db),
):
    """B 端：重新发布订单，并刷新有效期。"""
    order = await _get_managed_order(order_id, payload, db)
    if order.status in (OrderStatus.trial_in_progress, OrderStatus.completed):
        raise HTTPException(status_code=400, detail="试课中或已完成订单不能直接重新发布")

    await _ensure_reopenable(db, [order.id])
    await _reset_applications_for_republish(db, order)
    order.status = OrderStatus.recruiting
    order.selected_teacher_id = None
    _refresh_order_expiry(order, utcnow())
    # 先提交再同步 Redis：回滚时不会在地图上留下幽灵订单（P2-9）
    await db.commit()
    await _sync_order_geo(order)
    return _build_order_detail(order)
