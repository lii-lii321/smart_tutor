"""
共享测试基座。

- 模块级注入默认环境变量（必须在任何测试 import config/database 之前生效）；
  存量测试文件在自身模块级直接赋值 os.environ 可正常覆盖。
- 提供按用例隔离的 db / client fixture（每用例独立临时 SQLite + 全新 engine）。
- 提供造数工厂 make_tenant / make_teacher / make_order，吸收各文件重复样板。
"""
import itertools
import os
import sys
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from models.domain import Order, Teacher, Tenant

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TEACHER_SEQ = itertools.count(1)

_TMP = tempfile.NamedTemporaryFile(suffix="_conftest.db", delete=False)
_TMP.close()
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_TMP.name.replace(os.sep, '/')}")
os.environ.setdefault("DEV_MODE", "true")
os.environ.setdefault("AUTO_CREATE_SCHEMA", "false")
os.environ.setdefault("JWT_SECRET", "conftest-default-secret-0123456789abcdef")
os.environ.setdefault("OWNER_ACCESS_CODE", "conftest-boss-code")
# 认证门控默认关闭：既有用例依赖 API 注册教员直接投递；认证专项用例自行打开
os.environ.setdefault("TEACHER_VERIFY_GATE", "false")
# 环境变量置空覆盖本地 .env：防止订单导入的 BackgroundTasks 钩子在测试里发真实
# Embedding 请求（语义索引相关用例自行 monkeypatch services 层函数）
os.environ.setdefault("EMBEDDING_API_KEY", "")

BASE = "http://test"


def auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def tenant_token(tenant_id: int) -> str:
    from services.auth import create_jwt
    return create_jwt(sub=f"tenant_admin_{tenant_id}", role="tenant_admin", tenant_id=tenant_id)


def teacher_token(teacher_id: int) -> str:
    from services.auth import create_jwt
    return create_jwt(sub=f"teacher_{teacher_id}", role="teacher")


async def make_tenant(session, invite_code: str, *, is_active: bool = True, name: str = "测试中介") -> "Tenant":
    from models.domain import Tenant
    tenant = Tenant(
        tenant_name=name,
        invite_code=invite_code,
        contact_wechat="wx_test",
        password_hash="$2b$12$" + "x" * 53,  # 占位哈希：bcrypt(72字节截断)格式合法即可
        is_active=is_active,
    )
    session.add(tenant)
    await session.flush()
    return tenant


async def make_teacher(session, openid: str, *, phone: str | None = None, name: str = "测试教员") -> "Teacher":
    from models.domain import Gender, Teacher
    teacher = Teacher(
        openid=openid,
        name=name,
        gender=Gender.male,
        phone=phone or f"138{next(_TEACHER_SEQ):08d}",
        wechat_id=f"wx_{openid}",
        school="测试大学",
        is_985_211=True,
        # 测试教员默认已认证：认证闭环本身由 test_teacher_verification 专项覆盖
        verify_status="approved",
    )
    session.add(teacher)
    await session.flush()
    return teacher


async def make_order(session, tenant_id: int, raw_id: str, *, lng: float = 104.065735, lat: float = 30.659462) -> "Order":
    import datetime

    from models.domain import Order, OrderStatus
    from services.calculator import calculate_info_fee

    fee = calculate_info_fee(200.0, 2, False)  # 信息费400 = 定金100 + 尾款300（接单规则口径）
    order = Order(
        tenant_id=tenant_id,
        raw_id=raw_id,
        raw_text=f"【{raw_id}】测试订单文本",
        grade_subject="初三数学",
        requirements="",
        price_total="200/次",
        base_price=200.0,
        weekly_frequency=2,
        is_summer_vacation=False,
        calculated_info_fee=fee["total_info_fee"],
        deposit_amount=fee["deposit"],
        balance_amount=fee["balance"],
        fuzzy_address="成都市天府大道",
        lng=lng,
        lat=lat,
        status=OrderStatus.recruiting,
        expired_at=utcnow() + datetime.timedelta(hours=72),
    )
    session.add(order)
    await session.flush()
    return order


async def _reset_engine(database_mod, settings, url: str) -> None:
    """更换 DATABASE_URL 并丢弃全局 engine 缓存（Windows 下先释放文件句柄）。"""
    settings.DATABASE_URL = url
    engine = database_mod._engine
    if engine is not None:
        try:
            await engine.dispose()
        except Exception:
            pass
    database_mod._engine = None
    database_mod._async_sessionmaker = None


async def _new_session(tmp_path):
    import database as database_mod
    import models.domain  # noqa: F401  必须先注册模型，否则 create_all 建不出表
    from config import settings
    from database import _get_sessionmaker, init_db

    # TEST_DATABASE_URL（如 CI 的 MySQL service 容器）优先：业务子集可在真实方言下验证，
    # 每用例 drop_all + create_all 隔离（串行执行）。默认每用例独立临时 SQLite 文件，无残留。
    test_url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{(tmp_path / 'case.db').as_posix()}"
    await _reset_engine(database_mod, settings, test_url)
    if test_url.startswith("mysql"):
        from models.domain import Base

        engine = database_mod._get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    await init_db()
    sessionmaker = _get_sessionmaker()
    return sessionmaker


async def _dispose_engine() -> None:
    import database as database_mod
    engine = database_mod._engine
    if engine is not None:
        try:
            await engine.dispose()
        except Exception:
            pass
    database_mod._engine = None
    database_mod._async_sessionmaker = None


import httpx  # noqa: E402
import pytest  # noqa: E402

from utils.clock import utcnow  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_rate_limit_state():
    """限流器的进程内兜底计数是模块级全局：不清空会让用例结果依赖执行顺序
    （套件跑得快时，多个文件的登录调用挤进同一个 60s 窗口触发 429）。"""
    from middleware import rate_limit

    rate_limit._login_calls.clear()
    rate_limit._parse_calls.clear()
    rate_limit._ai_query_calls.clear()
    rate_limit._teacher_daily_calls.clear()
    rate_limit._tenant_daily_calls.clear()
    yield
    rate_limit._login_calls.clear()
    rate_limit._parse_calls.clear()
    rate_limit._ai_query_calls.clear()
    rate_limit._teacher_daily_calls.clear()
    rate_limit._tenant_daily_calls.clear()


@pytest.fixture()
async def fake_redis(monkeypatch):
    """把全局 Redis 单例替换为 fakeredis，使 get_redis_client 的所有调用方走真实 Redis 协议。"""
    from fakeredis import aioredis as fakeredis_aioredis

    import services.order_maintenance as order_maintenance

    redis = fakeredis_aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(order_maintenance, "_redis_client", redis)
    yield redis
    await redis.flushall()
    await redis.aclose()


@pytest.fixture()
async def db(tmp_path):
    """每用例独立全新数据库，yield 一个可直接造数的 AsyncSession。"""
    sessionmaker = await _new_session(tmp_path)
    async with sessionmaker() as session:
        yield session
    await _dispose_engine()


@pytest.fixture()
async def client(db):
    """依赖 db fixture 保证建表完成；ASGI 进程内调用，不触发 lifespan。"""
    from main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        yield c
