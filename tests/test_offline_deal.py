"""线下成交录账（FinancialType.offline_deal_in）回归锚。

背景：中介线下撮合成交、直接收钱，平台没有投递/收款流水。若只把订单标已完成
（batch-complete-by-codes），账目上没有这笔收入，等于把真实收入记丢了。
本接口要求中介填**实际收到**的金额，写一条 offline_deal_in 流水，
账目与现金一致；同时守住"有平台收款投递的单不得重复入账"。
"""
from datetime import UTC

import pytest
from sqlalchemy import select

from models.domain import Application, ApplicationStatus, FinancialRecord, FinancialType
from tests.conftest import auth_header, make_order, make_tenant, tenant_token


@pytest.mark.asyncio
async def test_offline_deal_records_income_and_completes_order(client, db):
    tenant = await make_tenant(db, "deal0001")
    order = await make_order(db, tenant.id, "DEAL-001")
    await db.commit()

    resp = await client.post(
        f"/api/v1/orders/{order.id}/offline-deal",
        json={"amount": 240, "teacher_name": "王老师", "remark": "线下微信转账"},
        headers=auth_header(tenant_token(tenant.id)),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["amount"] == 240
    assert body["order_status"] == "completed"
    # 应得信息费按传单规则回显（make_order: 200/次 × 2 次 × 1.0 = 400）
    assert body["expected_fee"] == 400

    # 接口内部已提交：刷新本会话里的对象再断言状态
    await db.refresh(order)
    assert order.status.value == "completed"

    record = (
        await db.scalars(
            select(FinancialRecord).where(FinancialRecord.order_id == order.id)
        )
    ).first()
    assert record is not None
    assert record.type == FinancialType.offline_deal_in
    assert float(record.amount) == 240
    # 线下撮合没有平台教员
    assert record.teacher_id is None
    assert "王老师" in (record.remark or "")


@pytest.mark.asyncio
async def test_offline_deal_rejects_duplicate_and_paid_application(client, db):
    tenant = await make_tenant(db, "deal0002")
    done_order = await make_order(db, tenant.id, "DEAL-002")
    paid_order = await make_order(db, tenant.id, "DEAL-003")
    await db.commit()

    headers = auth_header(tenant_token(tenant.id))
    first = await client.post(
        f"/api/v1/orders/{done_order.id}/offline-deal", json={"amount": 300}, headers=headers
    )
    assert first.status_code == 200

    # 同一单再录一次 → 拒绝（否则收入被记两遍）
    again = await client.post(
        f"/api/v1/orders/{done_order.id}/offline-deal", json={"amount": 300}, headers=headers
    )
    assert again.status_code == 409

    # 已有平台收款投递的单 → 拒绝，必须走投递审核完成
    from tests.conftest import make_teacher

    teacher = await make_teacher(db, "openid_deal_003", phone="13900009991")
    db.add(
        Application(
            order_id=paid_order.id,
            teacher_id=teacher.id,
            tenant_id=tenant.id,
            status=ApplicationStatus.deposit_paid,
        )
    )
    await db.commit()

    blocked = await client.post(
        f"/api/v1/orders/{paid_order.id}/offline-deal", json={"amount": 300}, headers=headers
    )
    assert blocked.status_code == 409
    assert "投递" in blocked.json()["detail"]


@pytest.mark.asyncio
async def test_offline_deal_rejects_non_positive_amount(client, db):
    tenant = await make_tenant(db, "deal0003")
    order = await make_order(db, tenant.id, "DEAL-004")
    await db.commit()

    resp = await client.post(
        f"/api/v1/orders/{order.id}/offline-deal",
        json={"amount": 0},
        headers=auth_header(tenant_token(tenant.id)),
    )
    # schema 层 gt=0 直接 422，不会写入任何流水
    assert resp.status_code == 422
    assert (
        await db.scalars(select(FinancialRecord).where(FinancialRecord.order_id == order.id))
    ).first() is None


@pytest.mark.asyncio
async def test_offline_deal_accepts_backdated_deal_at(client, db):
    """补录历史成交：成交日期按真实发生日入账（期间统计才不会全堆在录账当天）。

    边界：不得早于订单发布时间（成交不可能发生在订单之前）——这是防"编日期"的硬约束。
    """
    tenant = await make_tenant(db, "deal0006")
    order = await make_order(db, tenant.id, "DEAL-007")
    # 模拟"11 月发布的单、12 月才成交"：把订单发布时间前移，否则任何回填日都早于发布
    from datetime import datetime, timedelta

    now = datetime.now(UTC).replace(tzinfo=None)
    order.created_at = now - timedelta(days=10)
    await db.commit()
    headers = auth_header(tenant_token(tenant.id))

    # 早于订单发布时间 → 拒绝
    too_early = await client.post(
        f"/api/v1/orders/{order.id}/offline-deal",
        json={"amount": 200, "deal_at": "2026-01-01T10:00:00"},
        headers=headers,
    )
    assert too_early.status_code == 422
    assert "早于" in too_early.json()["detail"]

    # 晚于订单发布、早于当前 → 允许，且流水时间落到该日
    backdate = now - timedelta(days=3)
    ok = await client.post(
        f"/api/v1/orders/{order.id}/offline-deal",
        json={"amount": 200, "deal_at": backdate.isoformat()},
        headers=headers,
    )
    assert ok.status_code == 200, ok.text

    record = (
        await db.scalars(select(FinancialRecord).where(FinancialRecord.order_id == order.id))
    ).first()
    assert record is not None
    assert record.created_at.strftime("%Y-%m-%d %H:%M") == backdate.strftime("%Y-%m-%d %H:%M")


@pytest.mark.asyncio
async def test_financial_list_includes_teacherless_offline_records(client, db):
    """财务台账必须能查到线下录账（无教员）：inner join Teacher 会把它滤掉。"""
    tenant = await make_tenant(db, "deal0004")
    order = await make_order(db, tenant.id, "DEAL-005")
    await db.commit()

    headers = auth_header(tenant_token(tenant.id))
    resp = await client.post(
        f"/api/v1/orders/{order.id}/offline-deal", json={"amount": 500}, headers=headers
    )
    assert resp.status_code == 200

    listing = await client.get("/api/v1/financial-records/", headers=headers)
    assert listing.status_code == 200, listing.text
    data = listing.json()
    assert data["offline_deal_in"] == 500
    # 净收入必须计入线下录账，否则"账目有收入"这件事在概览上看不到
    assert data["net_amount"] == 500
    ids = {r["order_id"] for r in data["records"]}
    assert order.id in ids
    offline = next(r for r in data["records"] if r["order_id"] == order.id)
    assert offline["teacher_id"] is None
