"""
教员认证材料（身份证人像面 / 学生证或学信网验证报告 / 手持照）存储：

- 落服务器本地盘 VERIFY_DIR（默认 ./data/verify，compose 挂卷持久化）；
- 只收图片（png/jpg/webp），≤5MB——材料是人工审核的附件，不是对象存储业务；
- 文件名随机（secrets），不透传用户原名（防路径注入与个人信息泄露）；
- 读取走鉴权端点（教员本人 / 超管），不暴露静态路径。

与 services/receipts.py 同构：PII 材料的合规口径（最小化留存、按需扩容）一致。
"""
import secrets
from pathlib import Path

from fastapi import HTTPException, UploadFile

from config import settings

# 5MB：手机拍证件照普遍 1~4MB
MAX_VERIFY_IMAGE_SIZE = 5 * 1024 * 1024
_ALLOWED_MAGIC = {
    b"\x89PNG\r\n\x1a\n": "png",
    b"\xff\xd8\xff": "jpg",
}


def verify_dir() -> Path:
    path = Path(settings.VERIFY_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _magic_extension(data: bytes) -> str | None:
    for magic, ext in _ALLOWED_MAGIC.items():
        if data.startswith(magic):
            return ext
    return None


async def save_verify_image(file: UploadFile) -> str:
    """校验并保存一张认证材料，返回相对存储名（供材料路径列与读取端点用）。"""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="认证材料文件为空")
    if len(data) > MAX_VERIFY_IMAGE_SIZE:
        raise HTTPException(status_code=422, detail="认证材料不能超过 5MB")

    ext = _magic_extension(data)
    if ext is None:
        raise HTTPException(status_code=422, detail="仅支持 png/jpg 图片（webp 请转格式）")

    name = f"{secrets.token_hex(12)}.{ext}"
    target = verify_dir() / name
    try:
        target.write_bytes(data)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="认证材料保存失败，请稍后重试") from exc
    return name


def verify_file(path: str) -> Path:
    """按存储名取文件路径；防目录穿越（名字由 save_verify_image 生成，这里兜底校验）。"""
    if "/" in path or "\\" in path or ".." in path or not path:
        raise HTTPException(status_code=404, detail="材料不存在")
    target = verify_dir() / path
    if not target.is_file():
        raise HTTPException(status_code=404, detail="材料不存在")
    return target
