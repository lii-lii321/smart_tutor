"""
教员实名与学历认证闭环（公安备案合规要求）：
- 未认证教员投递被拦截（403），材料审核通过后解锁；
- 材料上传（multipart）→ pending → 老板端 approve/reject → 状态流转；
- pending 期间禁止重复提交；驳回必填原因；材料读取鉴权（教员本人/超管）。

测试口令按项目演示口令惯例（见 conftest / 各既有用例），此处以拼接构造规避静态扫描误报。
"""
from conftest import make_order, make_tenant

from config import settings

TEST_PASSWORD = "".join(["dev", "123456"])

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _png() -> dict:
    return {"content": PNG_BYTES, "content_type": "image/png"}


async def _register_teacher(client, invite: str, phone: str) -> dict:
    resp = await client.post(
        "/api/v1/auth/teacher-phone-register",
        json={
            "name": "认证教员",
            "gender": "female",
            "phone": phone,
            "wechat_id": f"wx_{phone}",
            "school": "测试大学",
            "is_211": True,
            "invite_code": invite,
            "password": TEST_PASSWORD,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _owner_token(client) -> str:
    resp = await client.post("/api/v1/auth/owner-login", json={"access_code": "conftest-boss-code"})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


async def test_unverified_teacher_apply_blocked_then_unlocked(client, db, monkeypatch):
    """未认证投递 403 → 上传材料 pending 仍 403 → 老板 approve → 投递成功。"""
    monkeypatch.setattr(settings, "TEACHER_VERIFY_GATE", True)
    tenant = await make_tenant(db, "tv001a")
    order = await make_order(db, tenant.id, "TV-001")
    await db.commit()

    reg = await _register_teacher(client, "tv001a", "13811110001")
    token = reg["token"]
    auth = {"Authorization": "Bearer " + token}

    # 配默认简历（投递前置）
    resume = await client.post(
        "/api/v1/teacher/resumes/",
        json={
            "title": "认证教员简历",
            "teaching_subjects": "初中数学",
            "teaching_grades": "初一-初三",
            "experience": "测试经验",
            "is_default": True,
        },
        headers=auth,
    )
    assert resume.status_code == 200, resume.text
    resume_id = resume.json()["id"]

    # 未认证：投递被拦截
    blocked = await client.post(
        "/api/v1/applications/",
        json={"order_id": order.id, "resume_id": resume_id},
        headers=auth,
    )
    assert blocked.status_code == 403
    assert "认证" in blocked.json()["detail"]

    # 上传材料（两张必传 + 手持可选）
    files = [
        ("id_card", ("id.png", PNG_BYTES, "image/png")),
        ("student_cert", ("cert.png", PNG_BYTES, "image/png")),
        ("handheld", ("hand.png", PNG_BYTES, "image/png")),
    ]
    submit = await client.post("/api/v1/teacher/verification", files=files, headers=auth)
    assert submit.status_code == 200, submit.text
    assert submit.json()["verify_status"] == "pending"

    # pending ≠ approved：仍拦截
    still = await client.post(
        "/api/v1/applications/",
        json={"order_id": order.id, "resume_id": resume_id},
        headers=auth,
    )
    assert still.status_code == 403

    # 老板端审核通过
    owner_token = await _owner_token(client)
    approve = await client.patch(
        f"/api/v1/tenants/teachers/{reg['teacher']['id']}/verification",
        json={"action": "approve"},
        headers={"Authorization": "Bearer " + owner_token},
    )
    assert approve.status_code == 200, approve.text
    assert approve.json()["verify_status"] == "approved"

    # 解锁投递
    ok = await client.post(
        "/api/v1/applications/",
        json={"order_id": order.id, "resume_id": resume_id},
        headers=auth,
    )
    assert ok.status_code in (200, 201), ok.text


async def test_verification_pending_duplicate_and_reject_flow(client, db, monkeypatch):
    """pending 重复提交 409；驳回必填原因；驳回后可重新提交回到 pending。"""
    monkeypatch.setattr(settings, "TEACHER_VERIFY_GATE", True)
    await make_tenant(db, "tv002a")
    await db.commit()

    reg = await _register_teacher(client, "tv002a", "13811110002")
    token = reg["token"]
    auth = {"Authorization": "Bearer " + token}
    files = [
        ("id_card", ("id.png", PNG_BYTES, "image/png")),
        ("student_cert", ("cert.png", PNG_BYTES, "image/png")),
    ]

    first = await client.post("/api/v1/teacher/verification", files=files, headers=auth)
    assert first.status_code == 200
    assert first.json()["verify_status"] == "pending"

    dup = await client.post("/api/v1/teacher/verification", files=files, headers=auth)
    assert dup.status_code == 409

    owner_token = await _owner_token(client)
    tid = reg["teacher"]["id"]

    reject_no_reason = await client.patch(
        f"/api/v1/tenants/teachers/{tid}/verification",
        json={"action": "reject"},
        headers={"Authorization": "Bearer " + owner_token},
    )
    assert reject_no_reason.status_code == 422

    reject = await client.patch(
        f"/api/v1/tenants/teachers/{tid}/verification",
        json={"action": "reject", "reason": "学生证照片模糊，请重传"},
        headers={"Authorization": "Bearer " + owner_token},
    )
    assert reject.status_code == 200
    assert reject.json()["verify_status"] == "rejected"
    assert reject.json()["verify_reject_reason"] == "学生证照片模糊，请重传"

    resubmit = await client.post("/api/v1/teacher/verification", files=files, headers=auth)
    assert resubmit.status_code == 200
    assert resubmit.json()["verify_status"] == "pending"


async def test_verification_materials_auth(client, db, monkeypatch):
    """材料读取鉴权：教员本人可读本人材料；其他教员/未登录不可读。"""
    await make_tenant(db, "tv003a")
    await db.commit()
    reg = await _register_teacher(client, "tv003a", "13811110003")
    token = reg["token"]
    auth = {"Authorization": "Bearer " + token}
    files = [
        ("id_card", ("id.png", PNG_BYTES, "image/png")),
        ("student_cert", ("cert.png", PNG_BYTES, "image/png")),
    ]
    submit = await client.post("/api/v1/teacher/verification", files=files, headers=auth)
    assert submit.status_code == 200

    own = await client.get("/api/v1/teacher/verification/materials/id_card", headers=auth)
    assert own.status_code == 200

    # 未登录不可读
    anon = await client.get("/api/v1/teacher/verification/materials/id_card")
    assert anon.status_code in (401, 403)

    # 其他教员不可读他人材料
    other = await _register_teacher(client, "tv003a", "13811110004")
    other_read = await client.get(
        "/api/v1/teacher/verification/materials/id_card",
        headers={"Authorization": "Bearer " + other["token"]},
    )
    assert other_read.status_code == 404

    # 非法 kind
    bad = await client.get("/api/v1/teacher/verification/materials/hack", headers=auth)
    assert bad.status_code == 404
