"""teacher verification: 实名与学历认证状态 + 材料存储路径

公安备案合规要求（2026-11-19 审核员提示）：教员的姓名/学校/学历属第三方个人信息，
未经核验不得采信与对外展示。本迁移为教员增加认证闭环的持久化字段：

- verify_status：none（未提交）/ pending（待人工审核）/ approved（已认证）/
  rejected（已驳回，可重新提交）；
- verify_reject_reason：驳回原因（教员端可见，重新提交时清除）；
- 三张认证材料的落盘相对路径（身份证人像面 / 学生证或学信网验证报告 / 手持照），
  文件本体存 VERIFY_DIR（默认 ./data/verify，compose 挂卷持久化），读取走鉴权端点；
- verified_at：人工审核通过时间。

纯加列，不改写存量数据；存量教员 verify_status 默认 none = 未认证。

Revision ID: n9f4a7b3c8d2
Revises: m3b9e2c6f8a4
Create Date: 2026-11-23

"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'n9f4a7b3c8d2'
down_revision: Union[str, Sequence[str], None] = 'm3b9e2c6f8a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("teachers") as batch_op:
        batch_op.add_column(
            sa.Column(
                "verify_status",
                sa.String(20),
                nullable=False,
                server_default="none",
                comment="认证状态：none 未提交 / pending 待审核 / approved 已认证 / rejected 已驳回",
            )
        )
        batch_op.add_column(
            sa.Column("verify_reject_reason", sa.String(200), nullable=True, comment="驳回原因")
        )
        batch_op.add_column(
            sa.Column("id_card_path", sa.String(120), nullable=True, comment="身份证人像面存储名")
        )
        batch_op.add_column(
            sa.Column("student_cert_path", sa.String(120), nullable=True, comment="学生证/学信网验证报告存储名")
        )
        batch_op.add_column(
            sa.Column("handheld_path", sa.String(120), nullable=True, comment="手持身份证照存储名")
        )
        batch_op.add_column(
            sa.Column("verified_at", sa.DateTime(), nullable=True, comment="人工审核通过时间")
        )


def downgrade() -> None:
    with op.batch_alter_table("teachers") as batch_op:
        batch_op.drop_column("verified_at")
        batch_op.drop_column("handheld_path")
        batch_op.drop_column("student_cert_path")
        batch_op.drop_column("id_card_path")
        batch_op.drop_column("verify_reject_reason")
        batch_op.drop_column("verify_status")
