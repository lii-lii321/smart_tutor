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
        await db.scalars(select(FinancialRecord).where(FinancialRecord.order_id == order.id))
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

    只有"未来日期"被拦（那是编数）。早于平台录单日是合法的回填场景
    （平台上线前就谈成、事后补录），此时备注自动标注"回填"，对账可辨。
    """
    tenant = await make_tenant(db, "deal0006")
    order = await make_order(db, tenant.id, "DEAL-007")
    # 订单 10 天前发布，模拟"11 月发布的单"：回填日可以早于当前但晚于发布
    from datetime import datetime, timedelta

    now = datetime.now(UTC).replace(tzinfo=None)
    order.created_at = now - timedelta(days=10)
    await db.commit()
    headers = auth_header(tenant_token(tenant.id))

    # 未来日期 → 拒绝
    future = await client.post(
        f"/api/v1/orders/{order.id}/offline-deal",
        json={"amount": 200, "deal_at": (now + timedelta(days=2)).isoformat()},
        headers=headers,
    )
    assert future.status_code == 422
    assert "晚于" in future.json()["detail"]

    # 晚于发布、早于当前 → 允许，流水时间落到该日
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
    # 回填日早于录单日时才打标；本例晚于发布，不应打标
    assert "回填" not in (record.remark or "")


@pytest.mark.asyncio
async def test_offline_deal_backfill_earlier_than_order_is_annotated(client, db):
    """平台上线前谈成、事后补录：允许，但备注要标明成交早于录单日。"""
    tenant = await make_tenant(db, "deal0007")
    order = await make_order(db, tenant.id, "DEAL-008")
    await db.commit()

    from datetime import datetime, timedelta

    now = datetime.now(UTC).replace(tzinfo=None)
    early = now - timedelta(days=30)  # 早于订单录入（今天）
    resp = await client.post(
        f"/api/v1/orders/{order.id}/offline-deal",
        json={"amount": 240, "deal_at": early.isoformat()},
        headers=auth_header(tenant_token(tenant.id)),
    )
    assert resp.status_code == 200, resp.text

    record = (
        await db.scalars(select(FinancialRecord).where(FinancialRecord.order_id == order.id))
    ).first()
    assert record is not None
    assert record.created_at.strftime("%Y-%m-%d") == early.strftime("%Y-%m-%d")
    assert "回填" in (record.remark or "")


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
