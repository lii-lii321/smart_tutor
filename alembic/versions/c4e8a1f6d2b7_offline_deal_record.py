"""offline deal financial record

线下成交录账：financial_records.type 增加 offline_deal_in；
teacher_id 放开非空（线下撮合可能没有平台教员）。

Revision ID: c4e8a1f6d2b7
Revises: n9f4a7b3c8d2
Create Date: 2026-12-08
"""

import sqlalchemy as sa

from alembic import op

revision = "c4e8a1f6d2b7"
down_revision = "n9f4a7b3c8d2"
branch_labels = None
depends_on = None

_ENUM_NAME = "financialtype"
_OLD_TYPES = ("deposit_in", "balance_in", "refund_out", "forfeit")
_NEW_TYPES = _OLD_TYPES + ("offline_deal_in",)

_OLD_ENUM = sa.Enum(*_OLD_TYPES, name=_ENUM_NAME)
_NEW_ENUM = sa.Enum(*_NEW_TYPES, name=_ENUM_NAME)

# 只读计数用的轻量表对象（core 表达式会自动参数化）
_FIN_TABLE = sa.table(
    "financial_records",
    sa.column("type", sa.String),
    sa.column("teacher_id", sa.Integer),
)


def _offline_rows(bind) -> int:
    stmt = (
        sa.select(sa.func.count())
        .select_from(_FIN_TABLE)
        .where(_FIN_TABLE.c.type == sa.literal("offline_deal_in"))
    )
    return int(bind.execute(stmt).scalar_one())


def _teacherless_rows(bind) -> int:
    stmt = (
        sa.select(sa.func.count()).select_from(_FIN_TABLE).where(_FIN_TABLE.c.teacher_id.is_(None))
    )
    return int(bind.execute(stmt).scalar_one())


def upgrade() -> None:
    bind = op.get_bind()
    # MySQL 原生 ENUM 需整列重定义才能加值；SQLite 的 Enum 落成 VARCHAR，无需改类型
    if bind.dialect.name == "mysql":
        op.alter_column(
            "financial_records",
            "type",
            type_=_NEW_ENUM,
            existing_type=_OLD_ENUM,
            existing_nullable=False,
            existing_comment="交易类型",
        )
        op.alter_column(
            "financial_records",
            "teacher_id",
            existing_type=sa.Integer(),
            nullable=True,
            existing_comment="教员 ID",
            comment="教员 ID；线下成交录账无平台教员时为空（中介线下撮合）",
        )
        return

    # SQLite 不支持 ALTER COLUMN，batch 模式重建表
    with op.batch_alter_table("financial_records") as batch:
        batch.alter_column(
            "teacher_id",
            existing_type=sa.Integer(),
            nullable=True,
            existing_comment="教员 ID",
            comment="教员 ID；线下成交录账无平台教员时为空（中介线下撮合）",
        )


def downgrade() -> None:
    """回退前先拦住：线下录账流水不能靠迁移静默删除（财务对账红线）。"""
    bind = op.get_bind()
    offline = _offline_rows(bind)
    teacherless = _teacherless_rows(bind)
    if offline or teacherless:
        raise RuntimeError(
            "无法回退：financial_records 存在 "
            f"offline_deal_in 流水 {offline} 笔、teacher_id 为空流水 {teacherless} 笔。"
            "请先由业务方确认这些流水的处置（导出留档或改挂教员）后再执行降级。"
        )

    if bind.dialect.name == "mysql":
        op.alter_column(
            "financial_records",
            "teacher_id",
            existing_type=sa.Integer(),
            nullable=False,
            existing_comment="教员 ID；线下成交录账无平台教员时为空（中介线下撮合）",
            comment="教员 ID",
        )
        op.alter_column(
            "financial_records",
            "type",
            type_=_OLD_ENUM,
            existing_type=_NEW_ENUM,
            existing_nullable=False,
            existing_comment="交易类型",
        )
        return

    with op.batch_alter_table("financial_records") as batch:
        batch.alter_column(
            "teacher_id",
            existing_type=sa.Integer(),
            nullable=False,
            existing_comment="教员 ID；线下成交录账无平台教员时为空（中介线下撮合）",
            comment="教员 ID",
        )
