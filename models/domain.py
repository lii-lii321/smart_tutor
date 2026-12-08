"""
领域模型（SQLAlchemy 2.0 Mapped 声明式风格）。

2026-09-18 由 legacy Column() 机械迁移为 Mapped[]/mapped_column()：
DDL 元数据（类型/nullable/server_default/onupdate/comment/unique/索引/约束）逐列保持
不变——alembic check（模型 vs 迁移头漂移检测）与全量测试是等价性的护栏。
迁移动机：legacy Column 在类层面的静态类型是 Column[X]，实例访问的 Python 值类型
无法表达，mypy 全量误报；Mapped[] 让实例属性类型真实化，类型检查才可用。

relationship 均为反查集合且当前代码零直接使用，统一 write_only（2.0 推荐，
不随实例加载）；原 dynamic 懒加载在 2.0 已不建议新声明。
"""

import datetime
import enum
from decimal import Decimal

from sqlalchemy import (
    DECIMAL,
    TIMESTAMP,
    Boolean,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, WriteOnlyMapped, mapped_column, relationship

from database import Base


class Gender(str, enum.Enum):
    male = "male"
    female = "female"


class OrderStatus(str, enum.Enum):
    # 唯一事实来源：订单状态由投递流程派生（见 routers/v1/applications.py）
    # recruiting（招聘中）→ trial_in_progress（试课中，须先付定金）→ completed（成交）
    # 任意活跃状态可 → archived（归档）；试课失败/取消可 → recruiting（重新开放）
    recruiting = "recruiting"
    trial_in_progress = "trial_in_progress"
    completed = "completed"
    archived = "archived"

    # 以下状态已废弃，仅为兼容历史数据库行保留定义，不允许再写入。
    # 历史数据由 database.init_db 迁移为上面的活跃状态。
    pending_deposit = "pending_deposit"  # deprecated（候选阶段不再单独占状态，订单保持招聘中）
    pending_approval = "pending_approval"  # deprecated
    pending_balance = "pending_balance"  # deprecated


class ApplicationStatus(str, enum.Enum):
    pending = "pending"
    shortlisted = "shortlisted"
    trial_in_progress = "trial_in_progress"
    deposit_paid = "deposit_paid"
    balance_paid = "balance_paid"
    completed = "completed"
    rejected = "rejected"
    refunded = "refunded"
    # 试课失败/教员违约导致定金被没收：独立于"已拒绝"的终态，
    # 保证已收款项的处置结果与普通落选在状态上可区分（与台账没收流水对应）
    forfeited = "forfeited"


class FinancialType(str, enum.Enum):
    deposit_in = "deposit_in"
    balance_in = "balance_in"
    refund_out = "refund_out"
    forfeit = "forfeit"
    # 线下成交录账：中介线下撮合并已收到的信息费，不经平台投递流程（无对应平台教员）
    offline_deal_in = "offline_deal_in"


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_name: Mapped[str] = mapped_column(String(50), nullable=False, comment="中介/机构名称")
    invite_code: Mapped[str] = mapped_column(
        String(20), unique=True, nullable=False, comment="专属邀请码"
    )
    city: Mapped[str | None] = mapped_column(
        String(20),
        comment="所在城市（如：成都）：录单地理编码的城市锚点，多城市 SaaS 的租户属性",
    )
    contact_wechat: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="中介联系微信号"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="是否启用"
    )
    password_hash: Mapped[str | None] = mapped_column(
        String(100), comment="后台登录密码哈希（bcrypt）"
    )
    token_valid_after: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="早于该时间签发的 token 一律失效"
    )
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    # passive_deletes：write_only 集合禁止删除父行时全量加载子行；子行清理由
    # services/tenant_lifecycle 的级联删除显式处理（与 TeacherResume.applications 同款）
    orders: WriteOnlyMapped["Order"] = relationship(
        back_populates="tenant", lazy="write_only", passive_deletes=True
    )
    applications: WriteOnlyMapped["Application"] = relationship(
        back_populates="tenant", lazy="write_only", passive_deletes=True
    )
    financial_records: WriteOnlyMapped["FinancialRecord"] = relationship(
        back_populates="tenant", lazy="write_only", passive_deletes=True
    )


class Teacher(Base):
    __tablename__ = "teachers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    openid: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, comment="微信 OpenID"
    )
    name: Mapped[str] = mapped_column(String(20), nullable=False, comment="教员姓名")
    gender: Mapped[Gender] = mapped_column(Enum(Gender), nullable=False, comment="性别")
    phone: Mapped[str] = mapped_column(String(15), nullable=False, unique=True, comment="手机号")
    wechat_id: Mapped[str] = mapped_column(String(50), nullable=False, comment="微信号")
    school: Mapped[str] = mapped_column(String(50), nullable=False, comment="毕业/就读院校")
    is_985_211: Mapped[bool | None] = mapped_column(Boolean, default=False, comment="是否 985/211")
    is_985: Mapped[bool | None] = mapped_column(Boolean, default=False, comment="是否 985 院校")
    is_211: Mapped[bool | None] = mapped_column(Boolean, default=False, comment="是否 211 院校")
    is_double_first_class: Mapped[bool | None] = mapped_column(
        Boolean, default=False, comment="是否双一流院校"
    )
    major: Mapped[str | None] = mapped_column(String(50), comment="专业")
    grade: Mapped[str | None] = mapped_column(String(20), comment="年级")
    highlights: Mapped[str | None] = mapped_column(Text, comment="优势标签")
    password_hash: Mapped[str | None] = mapped_column(
        String(100), comment="登录密码哈希（bcrypt），未设置时仅可用微信登录"
    )
    is_banned: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, comment="是否被平台封禁投递"
    )
    token_valid_after: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="早于该时间签发的 token 一律失效"
    )
    lng: Mapped[Decimal | None] = mapped_column(DECIMAL(10, 6), comment="常驻地经度")
    lat: Mapped[Decimal | None] = mapped_column(DECIMAL(10, 6), comment="常驻地纬度")
    home_area: Mapped[str | None] = mapped_column(
        String(100), comment="常驻地描述（如：成都·武侯区），用于展示与地理编码"
    )
    verify_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default="none",
        comment="认证状态：none 未提交 / pending 待审核 / approved 已认证 / rejected 已驳回",
    )
    verify_reject_reason: Mapped[str | None] = mapped_column(String(200), comment="驳回原因")
    id_card_path: Mapped[str | None] = mapped_column(String(120), comment="身份证人像面存储名")
    student_cert_path: Mapped[str | None] = mapped_column(
        String(120), comment="学生证/学信网验证报告存储名"
    )
    handheld_path: Mapped[str | None] = mapped_column(String(120), comment="手持身份证照存储名")
    verified_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="人工审核通过时间"
    )
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    applications: WriteOnlyMapped["Application"] = relationship(
        back_populates="teacher", lazy="write_only", passive_deletes=True
    )
    financial_records: WriteOnlyMapped["FinancialRecord"] = relationship(
        back_populates="teacher", lazy="write_only", passive_deletes=True
    )
    resumes: WriteOnlyMapped["TeacherResume"] = relationship(
        back_populates="teacher", lazy="write_only", passive_deletes=True
    )


class TeacherResume(Base):
    __tablename__ = "teacher_resumes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    teacher_id: Mapped[int] = mapped_column(Integer, ForeignKey("teachers.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(50), nullable=False, comment="简历名称")
    teaching_subjects: Mapped[str] = mapped_column(String(120), nullable=False, comment="可授科目")
    teaching_grades: Mapped[str] = mapped_column(String(120), nullable=False, comment="可授年级")
    experience: Mapped[str] = mapped_column(Text, nullable=False, comment="家教经历")
    strengths: Mapped[str | None] = mapped_column(Text, comment="个人优势")
    availability: Mapped[str | None] = mapped_column(String(120), comment="可授课时间")
    expected_rate: Mapped[str | None] = mapped_column(String(50), comment="期望课酬")
    is_default: Mapped[bool | None] = mapped_column(Boolean, default=False, comment="默认简历")
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )

    teacher: Mapped["Teacher"] = relationship(back_populates="resumes")
    # passive_deletes：write_only 集合禁止 flush 时全量加载；删除简历前调用方先显式
    # UPDATE applications 置空 resume_id（DB FK 无 ON DELETE 动作，不能仅靠数据库）
    applications: WriteOnlyMapped["Application"] = relationship(
        back_populates="resume", lazy="write_only", passive_deletes=True
    )

    __table_args__ = (Index("idx_teacher_resume", "teacher_id"),)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, comment="归属租户 ID"
    )
    raw_id: Mapped[str] = mapped_column(String(50), nullable=False, comment="上游原始编号")
    raw_text: Mapped[str] = mapped_column(Text, nullable=False, comment="原始微信聊天文本")
    grade_subject: Mapped[str] = mapped_column(String(50), nullable=False, comment="年级科目")
    requirements: Mapped[str | None] = mapped_column(Text, comment="教员要求")
    price_total: Mapped[str] = mapped_column(String(50), nullable=False, comment="原始课酬文本")
    base_price: Mapped[Decimal] = mapped_column(
        DECIMAL(8, 2), nullable=False, comment="单次标准课酬"
    )

    weekly_frequency: Mapped[int | None] = mapped_column(Integer, default=1, comment="每周上课次数")
    is_summer_vacation: Mapped[bool | None] = mapped_column(
        Boolean, default=False, comment="是否寒暑假单"
    )

    # 以下三列与 applications 快照、financial_records.amount 同为精算值存储段，
    # DECIMAL(10,2) 容纳 schema 极值精算 999999.99×14×1.5=20,999,999.79（F15）
    calculated_info_fee: Mapped[Decimal] = mapped_column(
        DECIMAL(10, 2), nullable=False, comment="全额信息费"
    )
    deposit_amount: Mapped[Decimal | None] = mapped_column(
        DECIMAL(10, 2), default=Decimal("100.00"), comment="锁定定金"
    )
    balance_amount: Mapped[Decimal] = mapped_column(
        DECIMAL(10, 2), nullable=False, comment="需补齐尾款"
    )

    exact_address: Mapped[str | None] = mapped_column(
        String(255), comment="真实门牌号与联系方式（尾款解锁）"
    )
    # VARCHAR(80)：ADR-0005 落库的是 "v1:"+base64(12B nonce+ct+16B tag) 密文，
    # 11 位手机号即 55 字符；旧宽 20 会在生产（PII_ENC_KEY + MySQL 严格模式）必触发 1406
    parent_phone: Mapped[str | None] = mapped_column(String(80), comment="家长联系电话（尾款解锁）")
    fuzzy_address: Mapped[str] = mapped_column(String(100), nullable=False, comment="模糊展示地址")
    subway_remark: Mapped[str | None] = mapped_column(String(100), comment="交通补丁")
    lng: Mapped[Decimal] = mapped_column(
        DECIMAL(10, 6), nullable=False, comment="订单地理编码经度，不做人工偏移"
    )
    lat: Mapped[Decimal] = mapped_column(
        DECIMAL(10, 6), nullable=False, comment="订单地理编码纬度，不做人工偏移"
    )

    # 与 legacy 声明一致：DB 层可空（未显式 nullable=False），写入路径恒有 default
    status: Mapped[OrderStatus | None] = mapped_column(
        Enum(OrderStatus), default=OrderStatus.recruiting, comment="订单状态"
    )
    selected_teacher_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="当前被选中的教员 ID"
    )
    expired_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP, nullable=False, comment="过期时间"
    )
    # 最近一次重开/刷新有效期的时刻：临期提醒按它划分"本周期"（notify_expiring_orders 去重）。
    # 管理端 PATCH 直接改 expired_at 时也会打标；NULL 表示从未重开过（首周期）
    expiry_refreshed_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="最近一次重开/刷新有效期的时刻"
    )
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )
    # 行级更新时间（ORM default/onupdate 维护，任何字段编辑都会刷新）：
    # 增量同步（语义索引过期检测）与后续数仓/ES 抽取依赖，勿在业务代码手工赋值
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP,
        server_default=func.current_timestamp(),
        default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )

    tenant: Mapped["Tenant"] = relationship(back_populates="orders")
    applications: WriteOnlyMapped["Application"] = relationship(
        back_populates="order", lazy="write_only", passive_deletes=True
    )

    __table_args__ = (
        Index("idx_tenant_status", "tenant_id", "status"),
        Index("idx_raw_id", "raw_id"),
        # 过期扫描：scheduler 归档 + 即将过期提醒 + 教员列表按到期排序都走这两个条件
        Index("idx_status_expired", "status", "expired_at"),
        # 列表页高频排序：B 端(租户+状态过滤)与 C 端(招聘中过滤)都按发布时间倒序分页，
        # 无此索引时对过滤结果集 filesort，深翻页越来越慢
        Index("idx_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("idx_status_created", "status", "created_at"),
        UniqueConstraint("tenant_id", "raw_id", name="uk_tenant_raw"),
    )


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orders.id"), nullable=False)
    teacher_id: Mapped[int] = mapped_column(Integer, ForeignKey("teachers.id"), nullable=False)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False)
    resume_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("teacher_resumes.id"), nullable=True
    )

    # 与 legacy 声明一致：DB 层可空（未显式 nullable=False），写入路径恒有 default
    status: Mapped[ApplicationStatus | None] = mapped_column(
        Enum(ApplicationStatus), default=ApplicationStatus.pending, comment="投递状态"
    )
    proposed_price: Mapped[Decimal | None] = mapped_column(
        DECIMAL(8, 2), nullable=True, comment="教员报价（自带价订单时填写）"
    )
    applied_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )
    shortlisted_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="被选中时间"
    )
    deposit_paid_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="支付定金时间"
    )
    balance_paid_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="补齐尾款时间"
    )
    rejected_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="被拒时间"
    )
    refunded_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="退款时间"
    )
    # 试课开始/成交完成时间（2026-10-18 补：此前这两动作无时间记录，
    # 教员端投递时间线"试课/成交"节点无时间可显）
    trial_started_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="开始试课时间（start_trial 写入）"
    )
    completed_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="成交完成时间（complete 写入）"
    )
    # 定金确认时的费率快照（confirm_deposit 写入）：之后的尾款/退款/没收一律读快照，
    # 教员付定金后中介改价不追溯；NULL 表示未确认过定金（含历史数据，资金节点回退现算）
    fee_total: Mapped[Decimal | None] = mapped_column(
        DECIMAL(10, 2), nullable=True, comment="定金确认时的全额信息费快照"
    )
    fee_deposit: Mapped[Decimal | None] = mapped_column(
        DECIMAL(10, 2), nullable=True, comment="定金确认时的定金金额快照"
    )
    fee_balance: Mapped[Decimal | None] = mapped_column(
        DECIMAL(10, 2), nullable=True, comment="定金确认时的尾款金额快照"
    )

    order: Mapped["Order"] = relationship(back_populates="applications")
    teacher: Mapped["Teacher"] = relationship(back_populates="applications")
    resume: Mapped["TeacherResume | None"] = relationship(back_populates="applications")
    tenant: Mapped["Tenant"] = relationship(back_populates="applications")

    __table_args__ = (
        UniqueConstraint("teacher_id", "order_id", name="uk_teacher_order"),
        # 订单维度的状态守卫（资金检查/投递列表）与租户维度待审统计的高频过滤
        Index("idx_app_order_status", "order_id", "status"),
        Index("idx_app_tenant_status", "tenant_id", "status"),
        # 教员"我的投递"高频过滤：teacher_id + 终态沉底排序需要 status 维度
        Index("idx_app_teacher_status", "teacher_id", "status"),
    )


class FinancialRecord(Base):
    __tablename__ = "financial_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orders.id"), nullable=False)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False)
    teacher_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("teachers.id"),
        nullable=True,
        comment="教员 ID；线下成交录账无平台教员时为空（中介线下撮合）",
    )

    amount: Mapped[Decimal] = mapped_column(DECIMAL(10, 2), nullable=False, comment="涉及金额")
    type: Mapped[FinancialType] = mapped_column(
        Enum(FinancialType), nullable=False, comment="交易类型"
    )
    remark: Mapped[str | None] = mapped_column(String(255))
    operator_role: Mapped[str | None] = mapped_column(
        String(20), comment="登记人角色：tenant_admin/super_admin/teacher"
    )
    # 收款/退款凭证（转账截图）：服务器本地盘相对路径；文件本体不受版本管理，
    # 删除用户/订单不删流水（对账红线），凭证随流水保留
    receipt_path: Mapped[str | None] = mapped_column(
        String(255), comment="收款凭证文件相对路径（空=未上传）"
    )
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    tenant: Mapped["Tenant"] = relationship(back_populates="financial_records")
    teacher: Mapped["Teacher"] = relationship(back_populates="financial_records")

    __table_args__ = (
        Index("idx_fin_tenant_created", "tenant_id", "created_at"),
        Index("idx_fin_teacher", "teacher_id"),
        # 恢复投递的资金守卫查询（applications.py restore）按 order_id+teacher_id 精确匹配
        Index("idx_fin_order_teacher", "order_id", "teacher_id"),
    )


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    teacher_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("teachers.id"), nullable=True, comment="C 端接收教员"
    )
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="B 端接收租户（与 teacher_id 二选一）"
    )
    title: Mapped[str] = mapped_column(String(50), nullable=False, comment="通知标题")
    content: Mapped[str | None] = mapped_column(String(255), comment="通知正文")
    application_id: Mapped[int | None] = mapped_column(Integer, comment="关联投递，可空")
    order_id: Mapped[int | None] = mapped_column(Integer, comment="关联订单，可空")
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )
    read_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="已读时间"
    )
    # 软删标记：用户主动删除时刻。行保留——调度器临期提醒按 (order_id, title, 周期)
    # 去重锚定通知行，硬删会让被删掉的提醒每 5 分钟重建一次；列表/未读统计过滤本列
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="软删标记：用户删除时刻，NULL=未删除"
    )

    __table_args__ = (
        Index("idx_notification_teacher", "teacher_id", "read_at"),
        Index("idx_notification_tenant", "tenant_id", "read_at"),
        Index("idx_notification_order", "order_id"),
        # B 端通知列表按创建时间倒序分页
        Index("idx_notification_tenant_created", "tenant_id", "created_at"),
    )


class OrderReview(Base):
    """中介对成交教员的评价：一单一评，进教员信用与推荐分。"""

    __tablename__ = "order_reviews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id"), nullable=False, unique=True
    )
    application_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="成交的投递")
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False)
    teacher_id: Mapped[int] = mapped_column(Integer, ForeignKey("teachers.id"), nullable=False)
    rating: Mapped[int] = mapped_column(Integer, nullable=False, comment="评分 1-5 星")
    comment: Mapped[str | None] = mapped_column(String(255), comment="评语")
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )

    __table_args__ = (Index("idx_order_review_teacher", "teacher_id"),)


class TenantTeacherBlacklist(Base):
    """中介级教员黑名单：仅限制本租户，全局封禁仍是平台老板的权限。"""

    __tablename__ = "tenant_teacher_blacklist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False)
    teacher_id: Mapped[int] = mapped_column(Integer, ForeignKey("teachers.id"), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), comment="拉黑原因")
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "teacher_id", name="uk_tenant_teacher_black"),
        Index("idx_blacklist_tenant", "tenant_id"),
        # 投递/推荐/清场按教员查黑名单（teacher_id 在唯一约束第二列时走不了索引）
        Index("idx_blacklist_teacher", "teacher_id"),
    )


class TeacherSubscription(Base):
    """
    教员找单订阅（一教员一份偏好，PUT 幂等覆盖）。

    subjects/grades 存规范名逗号分隔（与 recommendation 别名表口径一致），
    空字段 = 不限。新订单入库后由 services/subscription_push 按偏好匹配并
    发站内信；匹配只会"多推给他可能想看的单"，硬门槛（封禁/拉黑/已投递）
    在推送侧排除。
    """

    __tablename__ = "teacher_subscriptions"

    teacher_id: Mapped[int] = mapped_column(Integer, ForeignKey("teachers.id"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, comment="订阅开关")
    subjects: Mapped[str | None] = mapped_column(
        String(120), comment="订阅科目，规范名逗号分隔（如：数学,英语）；空=不限"
    )
    grades: Mapped[str | None] = mapped_column(
        String(60), comment="订阅学段：小学/初中/高中逗号分隔；空=不限"
    )
    min_base_price: Mapped[Decimal | None] = mapped_column(
        DECIMAL(8, 2), comment="单次课酬下限；空=不限"
    )
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )


class AuditLog(Base):
    """
    资金操作审计：回答"谁、何时、从哪个 IP 确认了哪笔资金操作"。

    actor_id 语义随 actor_role 变化：tenant_admin → 租户 ID；teacher → 教员 ID；
    super_admin → 0（无对应账号行）。与 financial_records.operator_role 互补：
    流水记录"钱怎么动"，审计记录"谁动的"。
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="数据归属租户（教员取消时为其投递目标租户）"
    )
    actor_role: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="操作人角色：tenant_admin/super_admin/teacher"
    )
    actor_id: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="操作人 ID（随角色：租户 ID / 教员 ID / 0）"
    )
    action: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        comment="动作：confirm_deposit/confirm_balance/trial_failed/forfeit/cancel/complete/address_unlock",
    )
    object_type: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="对象类型：application"
    )
    object_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="对象 ID（投递 ID）")
    ip: Mapped[str | None] = mapped_column(String(45), comment="客户端 IP（IPv6 最长 45 字符）")
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    __table_args__ = (
        Index("idx_audit_tenant_created", "tenant_id", "created_at"),
        Index("idx_audit_object", "object_type", "object_id"),
        # 超管审计列表不带租户过滤、按创建时间倒序，需要单列索引兜底排序
        Index("idx_audit_created", "created_at"),
    )


class OutboundMessage(Base):
    """
    出站消息队列（触达通道）：站内信之外的推送（Webhook/企业微信/短信等）在此排队，
    由 scheduler 异步投递。

    为什么走队列表而不是请求内直发：
    - 与站内信同事务提交——业务回滚时不会发出"假通知"；
    - 通道故障时消息留痕可重试（attempts 上限后转 dead 人工排查），
      不拖慢也不阻塞业务请求。
    """

    __tablename__ = "outbound_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="事件标识：teacher.notify/tenant.application_received 等",
    )
    title: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="标题（与站内信同口径截断）"
    )
    content: Mapped[str | None] = mapped_column(String(255), comment="正文")
    teacher_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="目标教员（点对点通道如短信按此取手机号）"
    )
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="目标租户")
    status: Mapped[str] = mapped_column(
        String(10),
        default="pending",
        nullable=False,
        comment="pending/sent/failed/dead（重试耗尽）",
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(
        String(255), comment="最近一次投递失败原因（截断）"
    )
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )
    sent_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="成功投递时间"
    )

    __table_args__ = (
        # 投递轮询：按状态取待发队列；sent_at 供投递延迟观测
        Index("idx_outbound_status", "status", "id"),
    )


class KnowledgeDocument(Base):
    """
    AI 知识库文档（阶段 1b）：中介上传的运营规则/业务手册/流程说明。

    tenant_id=NULL 表示平台公共库（所有租户可读，仅 super_admin 可写）；
    租户文档仅本租户可读可管。软删（deleted_at）后检索不可见、行保留以便
    追溯；向量切片随文档删除一并硬删（可由原文重建，无需留档）。
    """

    __tablename__ = "knowledge_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=True, comment="归属租户（NULL=平台公共库）"
    )
    title: Mapped[str] = mapped_column(String(100), nullable=False, comment="文档标题")
    source_type: Mapped[str] = mapped_column(
        String(10), nullable=False, default="paste", comment="来源：paste/txt/md"
    )
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="文档正文")
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default="pending", comment="处理状态：pending/ready/failed"
    )
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="切片数量")
    fail_reason: Mapped[str | None] = mapped_column(String(255), comment="处理失败原因（截断）")
    created_by_role: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="上传人角色：tenant_admin/super_admin"
    )
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, nullable=True, comment="软删标记"
    )

    __table_args__ = (
        Index("idx_kb_doc_tenant", "tenant_id", "deleted_at"),
        Index("idx_kb_doc_status", "status"),
    )


class KnowledgeChunk(Base):
    """
    知识库切片：检索的最小单元。向量以 float32 BLOB 内嵌存储（L2 归一化后
    余弦相似度退化为点积）。规模决策（技术审计 §3.3）：租户过滤在 SQL 完成、
    相似度在应用层计算，单租户百~千片量级延迟毫秒级；规模化时平移专用向量库，
    本表即迁移源数据。
    """

    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("knowledge_documents.id"), nullable=False
    )
    tenant_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("tenants.id"),
        nullable=True,
        comment="冗余文档租户（检索免 join，与文档一致）",
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, comment="切片在文档内的序号")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="切片原文（引用展示用）")
    embedding: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, comment="向量 float32 小端 BLOB（已 L2 归一化）"
    )
    embedding_dim: Mapped[int] = mapped_column(Integer, nullable=False, comment="向量维度")
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    __table_args__ = (
        Index("idx_kb_chunk_doc", "document_id"),
        Index("idx_kb_chunk_tenant", "tenant_id"),
    )


class AiQueryLog(Base):
    """
    AI 助手调用日志：意图/提问/命中/耗时，用于成本核算与答案追溯。
    独立于 AuditLog（资金审计）：AI 调用高频且非资金动作，混入会稀释审计语义。
    """

    __tablename__ = "ai_query_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="发起租户（super_admin 平台查询为空）"
    )
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False, comment="发起角色")
    actor_id: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="发起者 ID（租户 ID；super_admin 为 0）"
    )
    intent: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="意图：find_orders/knowledge"
    )
    question: Mapped[str] = mapped_column(
        String(500), nullable=False, comment="用户提问原文（截断）"
    )
    answer_chars: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="回答字符数"
    )
    hit_document_ids: Mapped[str | None] = mapped_column(Text, comment="命中文档 ID 的 JSON 数组")
    latency_ms: Mapped[int | None] = mapped_column(Integer, comment="端到端耗时（毫秒）")
    created_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    __table_args__ = (Index("idx_ai_log_tenant_created", "tenant_id", "created_at"),)


class OrderSemanticIndex(Base):
    """
    订单语义索引（阶段 2）：一单一向量，供"相似订单"检索。

    索引文本只含白名单业务字段——parent_phone / exact_address / raw_text
    永不进入（见 services/order_semantic.order_index_text，由测试锁定）。
    查询永远以实时 orders 表做租户/状态复核，本表只是加速结构、不是事实
    来源：状态流转（归档/重开）不需要改写本表。
    """

    __tablename__ = "order_semantic_index"

    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orders.id"), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False)
    content: Mapped[str] = mapped_column(
        Text, nullable=False, comment="索引文本（白名单字段拼接，与向量对应）"
    )
    embedding: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, comment="向量 float32 小端 BLOB（已 L2 归一化）"
    )
    embedding_dim: Mapped[int] = mapped_column(Integer, nullable=False, comment="向量维度")
    synced_at: Mapped[datetime.datetime | None] = mapped_column(
        TIMESTAMP, server_default=func.current_timestamp()
    )

    __table_args__ = (Index("idx_osi_tenant", "tenant_id"),)
