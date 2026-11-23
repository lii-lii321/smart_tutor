"""教员实名与学历认证（C 端上传 + 状态查询）。

公安备案合规要求：教员的姓名/学校/学历属第三方个人信息，未经核验不得采信与对外
展示。本路由提供材料上传与状态查询；人工审核（通过/驳回）在老板端教员管理
（routers/v1/tenants.py）。未认证教员被投递拦截（routers/v1/applications.py）。
"""
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from middleware.auth import TokenPayload, require_role
from models.domain import Teacher
from services.verify_materials import save_verify_image, verify_file

router = APIRouter(prefix="/api/v1/teacher/verification", tags=["教员认证"])

_KIND_COLUMNS = {
    "id_card": "id_card_path",
    "student_cert": "student_cert_path",
    "handheld": "handheld_path",
}


def _status_payload(teacher: Teacher) -> dict:
    return {
        "verify_status": teacher.verify_status,
        "reject_reason": teacher.verify_reject_reason,
        "has_id_card": bool(teacher.id_card_path),
        "has_student_cert": bool(teacher.student_cert_path),
        "has_handheld": bool(teacher.handheld_path),
        "verified_at": teacher.verified_at,
    }


async def _get_own_teacher(teacher_id: int, db: AsyncSession) -> Teacher:
    teacher = await db.get(Teacher, teacher_id)
    if not teacher:
        raise HTTPException(status_code=404, detail="教员不存在")
    return teacher


@router.get("")
async def get_verification(
    payload: TokenPayload = Depends(require_role("teacher")),
    db: AsyncSession = Depends(get_db),
):
    """教员查自己的认证状态与材料齐全情况。"""
    teacher = await _get_own_teacher(payload.teacher_id, db)
    return _status_payload(teacher)


@router.post("")
async def submit_verification(
    payload: TokenPayload = Depends(require_role("teacher")),
    db: AsyncSession = Depends(get_db),
    id_card: UploadFile | None = File(None, description="身份证人像面（未重传则保留已存材料）"),  # noqa: B008 — FastAPI 多部分上传标准写法
    student_cert: UploadFile | None = File(None, description="学生证/学信网报告（未重传则保留已存材料）"),  # noqa: B008
    handheld: UploadFile | None = File(None, description="手持身份证照（可选）"),  # noqa: B008
):
    """提交/重新提交认证材料（合并语义：未重传的槽位保留已存文件）。

    待审核中不可重复提交；被驳回可修改后重交（清除原因）。合成后必须
    身份证与学生证齐全，否则 422（防半套材料进入人工审核）。"""
    teacher = await _get_own_teacher(payload.teacher_id, db)
    if teacher.verify_status == "pending":
        raise HTTPException(status_code=409, detail="材料已在审核中，请耐心等待结果")

    if id_card is not None:
        teacher.id_card_path = await save_verify_image(id_card)
    if student_cert is not None:
        teacher.student_cert_path = await save_verify_image(student_cert)
    teacher.handheld_path = await save_verify_image(handheld) if handheld is not None else teacher.handheld_path

    if not teacher.id_card_path or not teacher.student_cert_path:
        raise HTTPException(status_code=422, detail="身份证人像面与学生证/学信网报告必须齐全")
    teacher.verify_status = "pending"
    teacher.verify_reject_reason = None
    await db.commit()
    await db.refresh(teacher)
    return _status_payload(teacher)


@router.get("/materials/{kind}")
async def read_verification_material(
    kind: str,
    payload: TokenPayload = Depends(require_role("teacher")),
    db: AsyncSession = Depends(get_db),
):
    """教员读取本人已上传的认证材料（鉴权，不暴露静态路径）。"""
    if kind not in _KIND_COLUMNS:
        raise HTTPException(status_code=404, detail="材料不存在")
    teacher = await _get_own_teacher(payload.teacher_id, db)
    path = getattr(teacher, _KIND_COLUMNS[kind])
    if not path:
        raise HTTPException(status_code=404, detail="该材料尚未上传")
    target = verify_file(path)
    media_type = "image/png" if target.suffix == ".png" else "image/webp" if target.suffix == ".webp" else "image/jpeg"
    return FileResponse(target, media_type=media_type)
