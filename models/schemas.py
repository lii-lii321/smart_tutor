from __future__ import annotations

import datetime
import re
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from models.domain import ApplicationStatus, Gender, OrderStatus


def _validate_password_complexity(v: str) -> str:
    """新设密码必须同时包含字母和数字；登录不校验复杂度，避免锁死历史弱密码用户。"""
    if not re.search(r"[A-Za-z]", v) or not re.search(r"\d", v):
        raise ValueError("密码需至少 6 位，且同时包含字母和数字")
    return v


# ── 教员 ──


class TeacherRegisterRequest(BaseModel):
    """C 端：教员注册"""

    name: str = Field(..., min_length=1, max_length=20)
    gender: Gender
    phone: str = Field(..., min_length=11, max_length=15)
    wechat_id: str = Field(..., min_length=1, max_length=50)
    school: str = Field(..., min_length=1, max_length=50)
    is_985_211: bool = False
    is_985: bool = False
    is_211: bool = False
    is_double_first_class: bool = False
    major: str | None = Field(None, max_length=50)
    grade: str | None = Field(None, max_length=20)
    # 大文本入参设上限：Text 列可写，无上限时单请求可塞入 MB 级文本并进入推荐评分正则
    highlights: str | None = Field(None, max_length=2000)
    lng: Decimal | None = None
    lat: Decimal | None = None


class TeacherSummary(BaseModel):
    id: int
    name: str
    gender: Gender
    school: str
    is_985_211: bool
    is_985: bool = False
    is_211: bool = False
    is_double_first_class: bool = False
    major: str | None
    grade: str | None
    highlights: str | None
    # 联系方式仅下发给出过该接口的调用方（教员只看自己，B 端用于线下沟通收定金）
    phone: str | None = None
    wechat_id: str | None = None
    # 信用画像：由投递列表接口按批量聚合填充
    completed_count: int = 0
    violation_count: int = 0
    avg_rating: float | None = None

    model_config = {"from_attributes": True}


class TeacherResponse(BaseModel):
    id: int
    name: str
    gender: Gender
    school: str
    is_985_211: bool
    is_985: bool = False
    is_211: bool = False
    is_double_first_class: bool = False
    major: str | None
    grade: str | None
    highlights: str | None
    # 教员自己的资料（仅本人 token 可见），编辑资料时用于回填
    phone: str | None = None
    wechat_id: str | None = None
    lng: float | None = None
    lat: float | None = None
    home_area: str | None = None
    # 认证状态：none 未提交 / pending 待审核 / approved 已认证 / rejected 已驳回
    verify_status: str = "none"
    verify_reject_reason: str | None = None

    model_config = {"from_attributes": True}


class TeacherProfileUpdate(BaseModel):
    """教员自助编辑基础资料与常驻地；未传字段不修改。"""

    name: str | None = Field(None, min_length=1, max_length=20)
    gender: Gender | None = None
    wechat_id: str | None = Field(None, min_length=1, max_length=50)
    school: str | None = Field(None, min_length=1, max_length=50)
    major: str | None = Field(None, max_length=50)
    grade: str | None = Field(None, max_length=20)
    highlights: str | None = Field(None, max_length=2000)
    home_area: str | None = Field(None, max_length=100)
    lng: float | None = Field(None, ge=-180, le=180)
    lat: float | None = Field(None, ge=-90, le=90)


class TeacherResumeBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=50)
    teaching_subjects: str = Field(..., min_length=1, max_length=120)
    teaching_grades: str = Field(..., min_length=1, max_length=120)
    # 大文本入参设上限：简历全文会进入匹配评分的正则归一化，无上限可被塞入超大文本
    experience: str = Field(..., min_length=1, max_length=5000)
    strengths: str | None = Field(None, max_length=2000)
    availability: str | None = Field(None, max_length=120)
    expected_rate: str | None = Field(None, max_length=50)
    is_default: bool = False


class TeacherResumeCreate(TeacherResumeBase):
    pass


class TeacherResumeUpdate(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=50)
    teaching_subjects: str | None = Field(None, min_length=1, max_length=120)
    teaching_grades: str | None = Field(None, min_length=1, max_length=120)
    experience: str | None = Field(None, min_length=1, max_length=5000)
    strengths: str | None = Field(None, max_length=2000)
    availability: str | None = Field(None, max_length=120)
    expected_rate: str | None = Field(None, max_length=50)
    is_default: bool | None = None


class TeacherResumeResponse(TeacherResumeBase):
    id: int
    teacher_id: int
    created_at: datetime.datetime
    updated_at: datetime.datetime | None = None

    model_config = {"from_attributes": True}


# ── 认证 ──


class WxLoginRequest(BaseModel):
    code: str = Field(..., description="wx.login() 返回的 code")


class PhoneInviteLoginRequest(BaseModel):
    phone: str = Field(..., min_length=11, max_length=15)
    invite_code: str = Field(..., min_length=1, max_length=20)
    password: str = Field(..., min_length=6, max_length=64)

    @field_validator("phone")
    @classmethod
    def valid_phone(cls, v: str) -> str:
        normalized = v.strip().replace(" ", "")
        if not normalized.isdigit() or len(normalized) != 11:
            raise ValueError("请输入 11 位手机号")
        return normalized

    @field_validator("invite_code")
    @classmethod
    def valid_invite_code(cls, v: str) -> str:
        return v.strip()


class PhoneInviteRegisterRequest(PhoneInviteLoginRequest):
    name: str = Field(..., min_length=1, max_length=20)
    gender: Gender
    wechat_id: str = Field(..., min_length=1, max_length=50)
    school: str = Field(..., min_length=1, max_length=50)
    is_985_211: bool = False
    is_985: bool = False
    is_211: bool = False
    is_double_first_class: bool = False
    major: str | None = Field(None, max_length=50)
    grade: str | None = Field(None, max_length=20)
    highlights: str | None = Field(None, max_length=2000)

    @field_validator("password")
    @classmethod
    def strong_password(cls, v: str) -> str:
        return _validate_password_complexity(v)


class OwnerLoginRequest(BaseModel):
    access_code: str = Field(..., min_length=1, max_length=50)


class TenantLoginRequest(BaseModel):
    invite_code: str = Field(..., min_length=1, max_length=20)
    password: str = Field(..., min_length=6, max_length=64)

    @field_validator("invite_code")
    @classmethod
    def valid_invite_code(cls, v: str) -> str:
        return v.strip()


class PasswordChangeRequest(BaseModel):
    old_password: str = Field(..., min_length=6, max_length=64)
    new_password: str = Field(..., min_length=6, max_length=64)

    @field_validator("new_password")
    @classmethod
    def strong_password(cls, v: str) -> str:
        return _validate_password_complexity(v)


class PasswordConfirmRequest(BaseModel):
    """危险操作的身份确认（注销等）：只需密码，不含新密码复杂度校验。"""

    password: str = Field(..., min_length=1, max_length=64)


class TenantBrief(BaseModel):
    id: int
    tenant_name: str
    invite_code: str
    # 教员端展示中介微信，便于线下沟通退定金/试课安排
    contact_wechat: str | None = None

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    token: str
    role: str
    teacher: TeacherResponse | None = None
    tenant: TenantBrief | None = None


class TenantCreateRequest(BaseModel):
    tenant_name: str = Field(..., min_length=1, max_length=50)
    contact_wechat: str = Field(..., min_length=1, max_length=50)
    invite_code: str | None = Field(None, min_length=4, max_length=20)
    # 不填时由服务端生成随机密码，明文仅在创建响应中返回一次
    password: str | None = Field(None, min_length=6, max_length=64)

    @field_validator("invite_code")
    @classmethod
    def normalize_invite_code(cls, v: str | None) -> str | None:
        return v.strip() if v else v

    @field_validator("password")
    @classmethod
    def strong_password(cls, v: str | None) -> str | None:
        return _validate_password_complexity(v) if v else v


class TenantStatusUpdate(BaseModel):
    is_active: bool


class TenantAdminResponse(BaseModel):
    id: int
    tenant_name: str
    invite_code: str
    contact_wechat: str
    is_active: bool
    created_at: datetime.datetime
    # 仅创建/重置密码时返回一次明文，其余场景为 None
    initial_password: str | None = None

    model_config = {"from_attributes": True}


class DemoTeacherResponse(BaseModel):
    id: int
    name: str
    phone: str
    school: str
    major: str | None
    grade: str | None
    highlights: str | None
    lng: float | None = None
    lat: float | None = None
    teaching_subjects: str | None = None
    teaching_grades: str | None = None


class TeacherAdminItem(BaseModel):
    """老板端教员管理列表项。"""

    id: int
    name: str
    gender: Gender
    phone: str
    school: str
    major: str | None
    grade: str | None
    is_banned: bool
    # 实名与学历认证（公安备案合规：未经核验的学校/学历不得采信与展示）
    verify_status: str = "none"
    verify_reject_reason: str | None = None
    verified_at: datetime.datetime | None = None
    created_at: datetime.datetime

    model_config = {"from_attributes": True}


class TeacherBanRequest(BaseModel):
    is_banned: bool


class TeacherVerificationReviewRequest(BaseModel):
    """老板端人工审核教员认证材料：approve 通过并点亮认证标识；reject 驳回并附原因。"""

    action: str = Field(..., pattern="^(approve|reject)$")
    reason: str | None = Field(None, max_length=200)


class DemoCountsResponse(BaseModel):
    tenants: int
    teachers: int
    resumes: int


class DemoDataResponse(BaseModel):
    counts: DemoCountsResponse
    tenants: list[TenantAdminResponse]
    teachers: list[DemoTeacherResponse]


# ── 订单解析 ──


class BatchParseRequest(BaseModel):
    raw_text: str = Field(
        ...,
        min_length=1,
        max_length=20000,
        description="微信聊天复制文本；上限 2 万字符，防止单请求放大 AI 调用费用",
    )


class ParsedOrderItem(BaseModel):
    raw_id: str
    raw_text: str
    grade_subject: str
    requirements: str | None = ""
    price_total: str = "待定"
    base_price: float = 0.0
    weekly_frequency: int = 1
    is_summer_vacation: bool = False
    address: str
    subway_remark: str | None = None
    lesson_count: int | None = None
    lesson_hours: float = 2.0

    # 服务端填充
    lng: float | None = None
    lat: float | None = None
    fuzzy_address: str | None = None
    calculated_info_fee: float | None = None
    deposit_amount: float | None = None
    balance_amount: float | None = None
    needs_manual_price: bool = False
    parser_source: str = "通用解析"
    parser_confidence: str = "medium"
    missing_fields: list[str] = Field(default_factory=list)
    needs_manual_review: bool = False


class BatchParseResponse(BaseModel):
    items: list[ParsedOrderItem]
    count: int
    # 部分段解析失败时的原因列表：成功段照常返回，失败原因随响应提示
    warnings: list[str] = Field(default_factory=list)


# ── 订单导入 ──


class OrderImportItem(BaseModel):
    # 字符串字段 max_length 与 orders 列宽对齐（domain.py/a9a54481a950），
    # 超长值在边界层 422，不再穿透到 MySQL 触发 DataError（F16）
    raw_id: str = Field(..., max_length=50)
    raw_text: str = Field(..., max_length=5000)
    grade_subject: str = Field(..., max_length=50)
    requirements: str | None = Field("", max_length=2000)
    price_total: str = Field(..., max_length=50)
    base_price: float = Field(..., ge=0, le=999999.99)
    weekly_frequency: int = Field(default=1, ge=1, le=14)
    is_summer_vacation: bool = False
    exact_address: str | None = Field(None, max_length=255)
    parent_phone: str | None = Field(None, max_length=20)
    subway_remark: str | None = Field(None, max_length=100)
    fuzzy_address: str = Field(..., max_length=100)
    # 经纬度范围约束：越界坐标会让 Redis GEOADD 失败，订单入库后却永远不上地图
    lng: float = Field(..., ge=-180, le=180)
    lat: float = Field(..., ge=-85, le=85)
    calculated_info_fee: float = Field(..., ge=0, le=999999.99)
    deposit_amount: float = Field(..., ge=0, le=999999.99)
    balance_amount: float = Field(..., ge=0, le=999999.99)

    @field_validator("base_price", "calculated_info_fee", "deposit_amount", "balance_amount")
    @classmethod
    def non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("金额不能为负数")
        return v


class BatchImportRequest(BaseModel):
    items: list[OrderImportItem] = Field(..., min_length=1, max_length=200)


class BatchImportResponse(BaseModel):
    imported: int
    skipped_duplicates: list[str] = []
    # 重录唤醒：raw_id 已存在（招聘中/已归档）的单被重新粘贴导入，
    # 刷新内容与有效期后复活/续期；已完成订单的重复编号仍归入 skipped
    awakened: list[str] = []


class OrderUpdateRequest(BaseModel):
    grade_subject: str | None = Field(None, min_length=1, max_length=50)
    # Text 列无列宽溢出风险，宽松上限仅防滥用并保持与导入模型同口径（F16）
    requirements: str | None = Field(None, max_length=2000)
    price_total: str | None = Field(None, min_length=1, max_length=50)
    base_price: float | None = Field(None, ge=0, le=999999.99)
    weekly_frequency: int | None = Field(None, ge=1, le=14)
    is_summer_vacation: bool | None = None
    exact_address: str | None = Field(None, max_length=255)
    parent_phone: str | None = Field(None, max_length=20)
    fuzzy_address: str | None = Field(None, min_length=1, max_length=100)
    subway_remark: str | None = Field(None, max_length=100)
    lng: float | None = Field(None, ge=-180, le=180)
    lat: float | None = Field(None, ge=-85, le=85)
    expired_at: datetime.datetime | None = None

    @field_validator("base_price")
    @classmethod
    def valid_base_price(cls, v: float | None) -> float | None:
        if v is not None and v < 0:
            raise ValueError("课酬不能为负数")
        return v


# ── 订单响应 ──


class OrderBrief(BaseModel):
    """地图 Marker 用的轻量数据"""

    id: int
    grade_subject: str
    price_total: str
    base_price: float
    weekly_frequency: int
    fuzzy_address: str
    subway_remark: str | None
    lng: float
    lat: float
    calculated_info_fee: float
    deposit_amount: float
    balance_amount: float
    needs_manual_price: bool = False
    created_at: datetime.datetime

    model_config = {"from_attributes": True}


class OrderDetailResponse(OrderBrief):
    raw_id: str
    raw_text: str
    requirements: str | None = None
    exact_address: str | None = None
    parent_phone: str | None = None
    is_summer_vacation: bool = False
    status: OrderStatus
    expired_at: datetime.datetime
    # 仅教员视角下发：对接中介微信（"联系对接中介"卡片用，B 端拥有该数据无需回传）
    contact_wechat: str | None = None


class AgentBoardResponse(BaseModel):
    tenant_name: str
    invite_code: str
    # 教员联系中介的微信（退定金、改约试课等线下沟通入口）
    contact_wechat: str | None = None
    orders: list[OrderBrief]


class PublicOrderDetail(BaseModel):
    """公开橱窗订单详情（免登录轻薄版）：白名单脱敏面，见 serializers.order_public_detail_payload。"""

    id: int
    raw_id: str
    grade_subject: str
    price_total: str
    base_price: float
    weekly_frequency: int
    fuzzy_address: str
    subway_remark: str | None
    lng: float
    lat: float
    calculated_info_fee: float
    deposit_amount: float
    balance_amount: float
    needs_manual_price: bool = False
    created_at: datetime.datetime
    raw_text: str
    requirements: str | None = None
    contact_wechat: str | None = None


class RecommendationScoreBreakdown(BaseModel):
    distance: int
    subject: int
    grade: int
    school: int
    price: int
    history: int


class RecommendedResumeSnapshot(TeacherResumeBase):
    id: int
    teacher_id: int

    model_config = {"from_attributes": True}


class TeacherOrderRecommendationItem(OrderBrief):
    status: OrderStatus
    total_score: int
    score_breakdown: RecommendationScoreBreakdown
    reasons: list[str]
    distance_km: float | None = None
    already_applied: bool = False
    application_id: int | None = None
    application_status: ApplicationStatus | None = None
    matched_subject: str | None = None
    matched_grade: str | None = None
    best_resume: RecommendedResumeSnapshot | None = None


class TeacherOrderRecommendationResponse(BaseModel):
    tenant_name: str
    invite_code: str
    count: int
    items: list[TeacherOrderRecommendationItem]


# ── 状态流转 ──


class TransitRequest(BaseModel):
    target_status: OrderStatus


class TransitResponse(BaseModel):
    order_id: int
    previous_status: OrderStatus
    current_status: OrderStatus


class BatchStatusUpdateRequest(BaseModel):
    order_ids: list[int] = Field(..., min_length=1, max_length=200)
    target_status: OrderStatus


class BatchStatusUpdateResponse(BaseModel):
    updated: int
    skipped: int = 0


class BatchArchiveByCodesRequest(BaseModel):
    """按编号批量归档：中介线下整理一份订单编号清单（raw_id 或数字 id 混合，
    支持逗号/分号/换行/空格分隔），一键从橱窗下架。"""

    codes: list[str] = Field(..., min_length=1, max_length=200)


class BatchArchiveByCodesResponse(BaseModel):
    archived: int
    # 编号能对上但状态不是招聘中（已完成/已归档）的数量：本就不在橱窗，无需归档
    skipped: int = 0
    # 完全没匹配到的编号（手误/他租户单），原样返回供中介核对
    not_found: list[str] = []


class BatchCompleteByCodesRequest(BaseModel):
    """按编号批量线下成交：线下撮合完成、未走平台投递流程的订单，
    中介粘贴编号清单（raw_id 或数字 id 混合）直达已完成入台账。"""

    codes: list[str] = Field(..., min_length=1, max_length=200)


class BatchCompleteByCodesResponse(BaseModel):
    completed: int
    # 编号能对上但状态不是招聘中（已完成/已归档）的数量：无需重复成交
    skipped: int = 0
    # 完全没匹配到的编号（手误/他租户单），原样返回供中介核对
    not_found: list[str] = []
    # 有已收款投递（定金/试课/尾款已动）的编号：必须走投递审核完成，防资金悬空
    blocked: list[str] = []


# ── 线下成交录账 ──


class OfflineDealRequest(BaseModel):
    """线下成交录账：线下撮合成功、中介已收到信息费的单，逐单登记真实金额。

    金额由中介按实际收款填写，不由系统推算——所以不设默认值，
    `expected_fee` 仅在响应里回显"按接单规则应得金额"供对照。
    """

    amount: float = Field(..., gt=0, le=999999.99, description="实际收到的信息费金额（元）")
    remark: str | None = Field(None, max_length=200)
    teacher_name: str | None = Field(
        None, max_length=50, description="线下承接老师姓名（非平台教员，仅备注）"
    )
    # 成交发生日期：补录历史成交时必填真实日期，否则流水全堆在录账当天，
    # 「本月/近7天」等期间口径会失真。不填=当前时间（即时录账场景）
    deal_at: datetime.datetime | None = Field(
        None, description="成交发生日期（ISO8601）；不填则记为当前时间"
    )


class OfflineDealResponse(BaseModel):
    order_id: int
    raw_id: str | None = None
    amount: float
    record_id: int
    order_status: str
    # 按接单规则应得信息费（订单上的 calculated 值），供中介核对少收/多收
    expected_fee: float = 0


# ── 地址解锁响应 ──


class AddressUnlockResponse(BaseModel):
    exact_address: str | None
    parent_phone: str | None


# ── 投递 ──


class ApplyOrderRequest(BaseModel):
    """教员投递入参。自带价订单必须传 proposed_price（>0 由路由校验以给出友好文案）。"""

    order_id: int
    resume_id: int | None = None
    proposed_price: float | None = Field(None, le=999999.99)


class TrialFailedRequest(BaseModel):
    """试课失败处置入参。负数金额由路由校验以给出友好文案。"""

    refund_amount: Decimal = Decimal("0")
    trial_paid_by_parent: Decimal = Decimal("0")
    is_teacher_violated: bool = False


class FeePreview(BaseModel):
    """该投递适用的费用基准（确认定金后为快照口径）。

    后端单点下发，前端只展示不复算费率——费率/定金规则改动不再需要双端同步。
    """

    total_info_fee: float
    deposit: float
    balance: float


class ApplicationResponse(BaseModel):
    id: int
    order_id: int
    raw_order_id: str | None = None
    teacher_id: int
    tenant_id: int
    tenant_name: str | None = None
    order_grade_subject: str | None = None
    order_price_total: str | None = None
    order_fuzzy_address: str | None = None
    resume_id: int | None = None
    resume: TeacherResumeResponse | None = None
    teacher: TeacherSummary | None = None
    status: ApplicationStatus
    proposed_price: float | None = None
    applied_at: datetime.datetime
    shortlisted_at: datetime.datetime | None = None
    deposit_paid_at: datetime.datetime | None = None
    balance_paid_at: datetime.datetime | None = None
    rejected_at: datetime.datetime | None = None
    refunded_at: datetime.datetime | None = None
    trial_started_at: datetime.datetime | None = None
    completed_at: datetime.datetime | None = None
    fee: FeePreview | None = None

    model_config = {"from_attributes": True}


# ── 财务 ──


class FinancialRecordResponse(BaseModel):
    id: int
    order_id: int
    tenant_id: int
    # 线下成交录账没有平台教员，teacher_id 为空
    teacher_id: int | None = None
    amount: float
    type: str
    remark: str | None
    operator_role: str | None = None
    created_at: datetime.datetime
    # 对账可读性：直接给出科目/原始单号/教员姓名，避免只有内部 ID 无法辨认
    order_subject: str | None = None
    order_raw_id: str | None = None
    teacher_name: str | None = None
    teacher_school: str | None = None
    raw_order_id: str | None = None  # 教员端结算单兼容字段
    # 收款凭证：True 表示有图可看（读取走 /receipts/{id} 鉴权端点，不暴露路径）
    has_receipt: bool = False

    model_config = {"from_attributes": True}


class FinancialSummaryResponse(BaseModel):
    deposit_in: float = 0
    balance_in: float = 0
    refund_out: float = 0
    forfeit: float = 0
    # 线下成交录账：中介线下撮合并收到的信息费（无平台教员/无投递流程）
    offline_deal_in: float = 0
    net_amount: float = 0
    records: list[FinancialRecordResponse]


class TenantRoiSummary(BaseModel):
    """中介工作台「本月为你」：当月经营数据聚合（UTC 自然月口径）。"""

    month: str
    orders_imported: int = 0
    applications_received: int = 0
    deals_completed: int = 0
    deposit_in: float = 0
    balance_in: float = 0
    refund_out: float = 0
    forfeit: float = 0
    net_amount: float = 0
    teacher_pool: int = 0


# ── 评价 ──


class ReviewCreateRequest(BaseModel):
    rating: int = Field(..., ge=1, le=5, description="1-5 星")
    comment: str | None = Field(None, max_length=255)


class OrderReviewResponse(BaseModel):
    id: int
    order_id: int
    application_id: int
    teacher_id: int
    rating: int
    comment: str | None
    created_at: datetime.datetime
    updated_at: datetime.datetime | None = None

    model_config = {"from_attributes": True}


# ── 教员费用结算 ──


class TeacherFeeSummaryResponse(BaseModel):
    """教员视角的费用汇总：信息费为教员支出。"""

    total_paid: float = 0  # 累计支付（定金 + 尾款）
    total_refunded: float = 0  # 累计已退
    total_forfeit: float = 0  # 累计被没收
    records: list[FinancialRecordResponse]


# ── 老板端经营看板 ──


class OwnerFunnelStats(BaseModel):
    applications_total: int = 0
    shortlisted: int = 0
    deposit_paid: int = 0
    completed: int = 0


class OwnerTenantRankItem(BaseModel):
    tenant_id: int
    tenant_name: str
    invite_code: str
    is_active: bool
    orders_total: int
    orders_recruiting: int
    orders_completed: int
    applications_total: int
    gmv: float


class OwnerStatsResponse(BaseModel):
    tenant_count: int
    active_tenant_count: int
    teacher_count: int
    banned_teacher_count: int = 0
    orders_recruiting: int
    orders_trial: int
    orders_completed: int
    orders_archived: int
    gmv_total: float
    refund_total: float
    forfeit_total: float
    funnel: OwnerFunnelStats
    ranking: list[OwnerTenantRankItem]


# ── 中介教员管理 ──


class BlacklistCreateRequest(BaseModel):
    reason: str | None = Field(None, max_length=255)


class MyTeacherItem(BaseModel):
    """中介视角的教员档案：与本租户发生过投递关系的教员。"""

    teacher_id: int
    name: str
    phone: str
    school: str | None = None
    gender: Gender
    applications_total: int
    completed_count: int
    violation_count: int
    avg_rating: float | None = None
    is_blacklisted: bool = False
    verify_status: str = "none"
    verify_reject_reason: str | None = None
    verified_at: datetime.datetime | None = None
    last_applied_at: datetime.datetime | None = None


class BlacklistItem(BaseModel):
    teacher_id: int
    name: str
    phone: str
    reason: str | None
    created_at: datetime.datetime


# ── OpenAPI 契约补齐（PLAN P0-6）：以下与既有路由的返回体逐字段对齐 ──


class OrderListItem(BaseModel):
    """GET /orders/ 列表项：教员视角坐标降精度，B 端保留精确坐标。"""

    id: int
    raw_id: str
    grade_subject: str
    price_total: str
    base_price: float
    fuzzy_address: str
    status: OrderStatus
    needs_manual_price: bool
    calculated_info_fee: float
    deposit_amount: float
    balance_amount: float
    weekly_frequency: int
    lng: float
    lat: float
    created_at: str | None = None
    expired_at: str | None = None


class OrderListResponse(BaseModel):
    items: list[OrderListItem]
    page: int
    page_size: int
    total: int


class ApplicationSummaryResponse(BaseModel):
    total_applications: int
    order_counts: dict[str, int]
    # 每单最新一条待审投递时间（ISO）：审核页左栏紧迫度标记用
    last_application_at: dict[str, str | None] = {}


class NotificationItem(BaseModel):
    id: int
    title: str
    content: str | None = None
    application_id: int | None = None
    order_id: int | None = None
    created_at: datetime.datetime
    is_read: bool


class NotificationListResponse(BaseModel):
    unread_count: int
    items: list[NotificationItem]


class UnreadCountResponse(BaseModel):
    """通知角标轮询的轻量载荷：只回未读数，不拉列表。"""

    unread_count: int


class NotificationDeleteRequest(BaseModel):
    """批量删除通知：由用户主动选择，不设自动清理。"""

    ids: list[int]


class TeacherMatchScoreBreakdown(BaseModel):
    """订单找教员的四维分。键名对齐教员侧 RecommendationScoreBreakdown 的
    subject/grade/distance/history——B 端信用分即历史成交与违约的算术结果；
    B 端不评院校/课酬两维，故不共用六维模型（缺维度不下发假 0 分）。"""

    subject: int
    grade: int
    distance: int
    history: int


class RecommendedTeacherItem(BaseModel):
    """订单找教员：为指定订单匹配的教员候选项（不含联系方式，邀约先行）。"""

    teacher_id: int
    name: str
    school: str | None = None
    major: str | None = None
    grade: str | None = None
    home_area: str | None = None
    completed_count: int = 0
    violation_count: int = 0
    avg_rating: float | None = None
    distance_km: float | None = None
    subject_matched: bool
    # 订阅意向：教员设置的找单偏好命中本单（与订阅推送同源匹配），比简历推测更强
    subscription_matched: bool = False
    total_score: float
    # OB-7（UI/UX 审计）：推荐可解释性——四维分数随列表下发，前端不再只展示排序结果
    score_breakdown: TeacherMatchScoreBreakdown | None = None


class InviteTeacherRequest(BaseModel):
    teacher_id: int


class MarkedResponse(BaseModel):
    marked: int


class MeResponse(BaseModel):
    sub: str
    role: str
    tenant_id: int | None = None


class DetailResponse(BaseModel):
    detail: str


class OkResponse(BaseModel):
    ok: bool


class BlacklistStatusItem(BaseModel):
    tenant_id: int
    tenant_name: str
    reason: str | None = None
    created_at: datetime.datetime


class AuditLogItem(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    tenant_id: int | None = None
    actor_role: str
    actor_id: int
    action: str
    object_type: str
    object_id: int
    ip: str | None = None
    created_at: datetime.datetime


class AuditLogListResponse(BaseModel):
    items: list[AuditLogItem]
    page: int
    page_size: int
    total: int


class InternalTenantStats(BaseModel):
    total: int
    active: int


class InternalTeacherStats(BaseModel):
    total: int
    banned: int


class InternalFinanceStats(BaseModel):
    deposit_in: float
    balance_in: float
    refund_out: float
    forfeit: float
    net_amount: float


class InternalAuditStats(BaseModel):
    total: int
    last_24h_by_action: dict[str, int]
    last_24h_by_role: dict[str, int]


class InternalStatsResponse(BaseModel):
    generated_at: datetime.datetime
    tenants: InternalTenantStats
    teachers: InternalTeacherStats
    orders: dict[OrderStatus, int]
    applications: dict[ApplicationStatus, int]
    finance: InternalFinanceStats
    audit: InternalAuditStats


# ── AI 助手（阶段 1a：自然语言找单）──


class FindOrdersRequest(BaseModel):
    """自然语言找单：一段话描述筛选需求（如"附近10公里时薪80以上的初中数学"）。

    anchor_lng/anchor_lat：客户端设备定位（可选）。"附近"未指参照地点时优先
    用它；用户在查询里写明了地点（如"武侯区"）时以文字锚点为准。"""

    query: str = Field(..., min_length=2, max_length=500)
    anchor_lng: float | None = Field(None, ge=-180, le=180)
    anchor_lat: float | None = Field(None, ge=-90, le=90)


class FindOrderConditions(BaseModel):
    """解析后的结构化条件：只回传实际生效的键，未识别项缺省 null。

    anchor 的两种形态：带 radius_km 是距离锚点；不带则是区域条件
    （fuzzy_address 包含匹配）。"""

    subject: str | None = None
    grade: str | None = None
    min_base_price: float | None = None
    max_base_price: float | None = None
    weekly_frequency: int | None = None
    radius_km: float | None = None
    anchor: str | None = None


class AiOrderListItem(OrderListItem):
    """找单结果卡片：订单列表同款字段 + 距离（无距离条件时为 null）。"""

    distance_km: float | None = None


class FindOrdersResponse(BaseModel):
    conditions: FindOrderConditions
    warnings: list[str] = []
    total_matched: int
    scanned: int
    items: list[AiOrderListItem]


# ── AI 助手（阶段 1b：知识库 + 问答）──


class KnowledgeDocCreateRequest(BaseModel):
    """上传知识文档（粘贴文本）：租户文档挂本租户；super_admin 上传即平台公共库。"""

    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field(..., min_length=1, max_length=50000)
    source_type: str = Field("paste", pattern="^(paste|txt|md)$")


class KnowledgeDocUpdateRequest(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=100)
    content: str | None = Field(None, min_length=1, max_length=50000)


class KnowledgeDocItem(BaseModel):
    id: int
    tenant_id: int | None = None
    title: str
    source_type: str
    status: str
    chunk_count: int
    fail_reason: str | None = None
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None


class KnowledgeDocListResponse(BaseModel):
    items: list[KnowledgeDocItem]
    total: int


class KnowledgeDocDetail(KnowledgeDocItem):
    content: str


class AssistantQueryRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=500)


class TeacherAssistantQueryRequest(BaseModel):
    """教员端 AI 问答：按邀请码定位教员正在浏览的橱窗中介，检索其知识库回答。"""

    question: str = Field(..., min_length=2, max_length=500)
    invite_code: str = Field(..., min_length=1, max_length=20)


class CitationItem(BaseModel):
    """回答引用来源：编号与回答中的 [n] 对应，snippet 供用户核对原文。"""

    index: int
    document_id: int
    title: str
    snippet: str
    score: float


class AssistantQueryResponse(BaseModel):
    answer: str
    citations: list[CitationItem] = []
    latency_ms: int | None = None


class SimilarOrderItem(AiOrderListItem):
    """相似订单卡片：订单列表同款字段 + 语义相似度（余弦，保留 4 位）。"""

    similarity: float


class SimilarOrdersResponse(BaseModel):
    items: list[SimilarOrderItem]


# ── 教员订阅推送 ──


class TeacherSubscriptionRequest(BaseModel):
    """教员订阅偏好保存（整体覆盖式）。subjects/grades 传规范名，空列表=不限。"""

    enabled: bool = True
    subjects: list[str] = Field(default_factory=list)
    grades: list[str] = Field(default_factory=list)
    min_base_price: float | None = Field(None, ge=0)


class TeacherSubscriptionResponse(BaseModel):
    enabled: bool
    subjects: list[str] = []
    grades: list[str] = []
    min_base_price: float | None = None
    updated_at: datetime.datetime | None = None
